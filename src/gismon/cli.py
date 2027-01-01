"""Command line: run the API or the worker, check the configuration, make tokens."""

import argparse
import asyncio
import sys

import uvicorn
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff

from . import config, logs, state
from .api import create_app
from .outcome import DOWN
from .probes import Prober
from .store import History
from .worker import Worker


def redis_client(settings: config.Settings) -> Redis:
    return Redis.from_url(
        settings.redis_url.get_secret_value(),
        decode_responses=True,
        socket_timeout=5,
        socket_connect_timeout=3,
        retry=Retry(ExponentialBackoff(cap=1), 2),
    )


def serve(settings: config.Settings, args: argparse.Namespace) -> None:
    logs.setup("api", settings.log_level)
    app = create_app(
        settings,
        config.load(settings.config_file),
        redis_client(settings),
        History(settings.database_url.get_secret_value()),
    )
    uvicorn.run(
        app, host=args.host, port=args.port, log_config=None, access_log=False, server_header=False
    )


def work(settings: config.Settings, _: argparse.Namespace) -> None:
    logs.setup("worker", settings.log_level)
    history = History(settings.database_url.get_secret_value(), size=2)
    worker = Worker(settings, config.load(settings.config_file), redis_client(settings), history)
    asyncio.run(worker.run())


async def _worker_alive(settings: config.Settings) -> bool:
    redis = redis_client(settings)
    try:
        return bool(await redis.exists(state.WORKER))
    finally:
        await redis.aclose()


def worker_health(settings: config.Settings, _: argparse.Namespace) -> None:
    if not asyncio.run(_worker_alive(settings)):
        sys.exit("no worker has reported in the last 20 seconds")


def check(settings: config.Settings, args: argparse.Namespace) -> None:
    """Run the configured checks once, print the results, and store nothing."""

    async def once() -> bool:
        prober, failed = Prober(), False
        for node in config.load(settings.config_file).nodes:
            if args.node not in (None, node.id):
                continue
            for c in node.checks:
                if c.type == "heartbeat":
                    continue
                result = await prober.run(c)
                failed |= result.status == DOWN
                ms = "" if result.latency_ms is None else f"{result.latency_ms:.0f} ms"
                print(f"{result.status:9} {node.id}/{c.name:16} {ms:>8}  {result.message}")
        await prober.close()
        return failed

    sys.exit(1 if asyncio.run(once()) else 0)


def main() -> None:
    parser = argparse.ArgumentParser(prog="gismon", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("api", help="run the API and the map")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(run=serve)
    commands.add_parser("worker", help="run the checks").set_defaults(run=work)
    commands.add_parser("worker-health", help="fail when no worker is running").set_defaults(
        run=worker_health
    )
    p = commands.add_parser("check", help="run the checks once and print the results")
    p.add_argument("node", nargs="?")
    p.set_defaults(run=check)
    p = commands.add_parser("validate", help="check the configuration file")
    p.set_defaults(run=lambda s, _: print(f"{len(config.load(s.config_file).nodes)} nodes, valid"))
    p = commands.add_parser("token", help="print the token of an edge node, or of 'admin'")
    p.add_argument("subject")
    p.set_defaults(run=lambda s, a: print(s.token(a.subject)))

    args = parser.parse_args()
    try:
        args.run(config.Settings(), args)
    except ValidationError as e:
        # Without the input values: they may be secrets.
        problems = e.errors(include_input=False, include_url=False, include_context=False)
        where = []
        for p in problems:
            name = ".".join(map(str, p["loc"]))
            where.append(
                f"  {'GISMON_' + name.upper() if e.title == 'Settings' else name}: {p['msg']}"
            )
        sys.exit("configuration error:\n" + "\n".join(where))


if __name__ == "__main__":
    main()
