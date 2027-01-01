# Cloud GIS Monitor

Watches the servers behind a GIS: PostGIS health, disks, backups, and the map services that people
use (WMS, WFS, WMTS, OGC API, ArcGIS, tiles). It shows every node on a live map, opens incidents,
and backs up its own PostGIS with tested restores.

![Map with nine nodes: one edge collector is down, two nodes are degraded](docs/map.png)

*Demo with simulated nodes and history.*

What sets it apart from a generic uptime checker:

- **It knows how GIS servers fail.** ArcGIS and OGC servers often report errors with HTTP 200. The
  checks read the reply, so a `Token Required` or a `ServiceException` counts as down.
- **It keeps working while PostGIS is down.** Live status is kept in Redis. Results wait there and are
  written to PostGIS when it returns, so an outage leaves no hole in its own history.
- **A backup counts only after a restore.** Every week the newest dump is restored into a scratch
  database, and a failed test shows on the map.

## Quick start

You need Docker with Compose 2.24 or later.

```bash
git clone https://github.com/saeedkhanzeerak/cloud-gis-monitor.git
cd cloud-gis-monitor
./scripts/make-env.sh                                  # writes .env with random passwords
docker compose --profile demo up -d --build --wait     # leave out "--profile demo" for real use
```

| Open | For |
|---|---|
| <http://localhost:8000> | Map and node details |
| <http://localhost:8000/docs> | API reference |
| <http://localhost:9090/alerts> | Prometheus alerts |

## How it works

```mermaid
flowchart LR
  subgraph targets[What is watched]
    pg[(PostGIS servers)]
    web[OGC, ArcGIS and<br>tile services]
    edge[Edge collectors]
  end
  subgraph stack[Docker Compose]
    worker[Worker<br>checks, incidents]
    redis[(Redis<br>live state, queue)]
    api[FastAPI<br>GeoJSON, MVT, metrics]
    db[(PostGIS<br>history)]
    backup[Backup service]
    store[(Backups<br>dumps, base, WAL)]
    prom[Prometheus<br>alert rules]
  end
  map[Map in the browser]
  pg & web --> worker
  edge -- heartbeat --> api
  worker --> redis
  worker -- history --> db
  worker -. age, size, restore test .-> store
  redis --> api
  db -- tiles, SLA --> api
  db -- WAL every 5 min --> store
  db --> backup --> store
  api --> prom
  api --> map
```

An incident opens after three bad results in a row and closes after two good ones. Its start is the
first bad result, so outages are not measured too short. Two workers can run side by side: one
checks, and the other takes over within 20 seconds.

## Watch your own servers

Edit [`config/monitor.yml`](config/monitor.yml), check it, and restart:

```bash
docker compose run --rm --no-deps api validate
docker compose run --rm worker check my-server      # run its checks once and print the results
docker compose up -d --force-recreate api worker
```

```yaml
nodes:
  - id: my-server
    name: Production GIS
    kind: server            # server, edge or service: sets the symbol on the map
    region: eu-west
    lon: -0.13
    lat: 51.51
    checks:
      - {type: postgres, dsn_env: MY_SERVER_DSN}
      - {type: ogc, service: WFS, url: "https://gis.example.org/geoserver/wfs", warn_ms: 1500}
```

| Check | Looks at |
|---|---|
| `postgres` | Connection, PostGIS and PROJ, connections in use, WAL archiving |
| `tables` | Table bloat, unused and invalid indexes, geometry columns without a spatial index |
| `disk` | Used space of a mounted path |
| `backup` | Age and size of the last dump, age of the base backup, last restore test |
| `http` | Status code, and optionally a text in the reply |
| `ogc` | `WMS`, `WFS`, `WMTS`, `WCS` capabilities, or `features` for OGC API |
| `arcgis` | A REST service. `token_env` names a variable that holds a token |
| `tile` | That the reply is really an image or a vector tile |
| `heartbeat` | An edge collector that reports in: silence, disk, upload queue |

Every web check also measures response time and certificate expiry.

For another database, create a login that can read statistics but no data. Put its address in a file
named `targets.env`, as `MY_SERVER_DSN=postgresql://gismon:...@host/database`, with the name that you
gave in `dsn_env`. Git ignores this file.

```sql
CREATE ROLE gismon LOGIN PASSWORD '...';
GRANT pg_monitor TO gismon;
CREATE EXTENSION pgstattuple;  -- optional: exact bloat instead of dead rows only
```

**Edge collectors** send a small report, because a firewall usually blocks the way in. Copy
[`edge/heartbeat.py`](edge/heartbeat.py), which needs only Python, and give each one its own token:

```bash
docker compose run --rm --no-deps api token edge-dubai
MONITOR_URL=https://monitor.example.org NODE_ID=edge-dubai NODE_TOKEN=... python3 heartbeat.py
```

## API

| Route | Returns |
|---|---|
| `GET /api/v1/summary` | Counts, open incidents, and whether a worker is running |
| `GET /api/v1/nodes` | All nodes. Filter with `status`, `kind`, `region` |
| `GET /api/v1/nodes.geojson` | The same as GeoJSON |
| `GET /api/v1/nodes/{id}` | One node, with table bloat and index problems |
| `GET /api/v1/nodes/{id}/checks/{check}/series?hours=24` | Response times |
| `GET /api/v1/incidents?status=open\|all&days=30` | Incidents |
| `GET /api/v1/sla?days=30` | Availability, outages and downtime per node. Time when the monitor was off is left out, and shown as coverage |
| `GET /tiles/nodes/{z}/{x}/{y}.mvt` | Vector tiles with the layers `nodes` and `links` |
| `POST /api/v1/nodes/{id}/heartbeat` | For collectors. Needs the token of that node |
| `POST /api/v1/nodes/{id}/check` | Check now. Needs the token of `admin` |
| `GET /healthz`, `/readyz`, `/metrics` | Liveness, readiness, Prometheus |

The GeoJSON and tile addresses work as layers in QGIS. `/readyz` stays ready without PostGIS, because
the live map still works then. It reports the database as `unavailable`.

## Backups and restore

| What | When | Kept |
|---|---|---|
| `pg_dump` of each database in `BACKUP_DATABASES` | Daily at `BACKUP_AT` (UTC) | 7 days, 4 weeks, 6 months, and everything from the last 48 hours |
| Base backup of the whole server | Weekly | 2 |
| WAL archive | At least every 5 minutes while data changes | As far back as the oldest base backup |
| Restore test of the newest dump | Weekly | The last result |

A missed backup runs as soon as the service is back. Change the numbers in `.env`.

```bash
# Back up now
docker compose exec backup backup.sh

# One database: list the dumps, restore beside the live one, or replace it
docker compose exec backup restore.sh gismon --list
docker compose exec backup restore.sh gismon --to gismon_check
docker compose exec backup restore.sh gismon --replace   # keeps the old one under a new name

# The whole server as it was at a moment: starts a copy on port 5433, beside the live one
PITR_TIME='2027-01-01 12:30:00+00' docker compose --profile pitr up -d --wait pitr
```

The moment must lie after the first base backup, and at least five minutes back, so that its WAL has
been archived. For a later one, first run `SELECT pg_switch_wal()` on the live server. Before another
point-in-time restore, remove the first copy:
`docker compose --profile pitr rm -sf pitr && docker volume rm gismon_pitr`.

> [!IMPORTANT]
> The backups are in a Docker volume on the same machine. They protect against mistakes and damaged
> data, not against losing the machine. Copy the `gismon_backups` volume to another place every day,
> for example with restic or rclone, and keep `.env` somewhere safe. On a new machine, start the stack,
> copy the backups into that volume, and run `restore.sh gismon --replace`.

## Security

- No container runs as root. File systems are read-only, and all Linux capabilities are dropped.
- PostGIS and Redis are on an internal network with no published port.
- The monitor's database login can read statistics, but not the data in other schemas.
- Each edge collector has its own token. A stolen one can only fake that collector.
- Targets come from the configuration file only. The API cannot be told to call an address.
- **The map has no login.** It listens on `127.0.0.1` only. To share it, put a reverse proxy with TLS
  and a login in front, and let only `/api/v1/nodes/*/heartbeat` through without one.

Logs are JSON, one object per line, with a request id that is also in the `X-Request-ID` header:

```json
{"ts": "2027-01-01T05:55:44.774+00:00", "level": "warning", "service": "worker", "logger": "gismon.worker", "message": "incident opened", "node_id": "core-db", "check": "postgres", "severity": "critical", "reason": "connection refused"}
```

## Kaggle notebook

[`kaggle/`](kaggle) has a notebook on 60 days of simulated logs from 12 nodes: outages, slow periods,
backups and SLA. It compares five anomaly detectors, tuned on one month and scored on the next.
Read [the notebook](https://www.kaggle.com/code/muhammadsaeedakhtar/gis-fleet-telemetry-anomalies-and-sla)
or get [the dataset](https://www.kaggle.com/datasets/muhammadsaeedakhtar/simulated-gis-fleet-telemetry)
on Kaggle, or build both here:

```bash
pip install -e ".[notebook]" && python kaggle/build.py --run
```

To publish the repository, the dataset and the notebook, see [RELEASING.md](RELEASING.md).

## Development

```bash
pip install -e ".[dev,notebook]"
ruff check . && shellcheck -x scripts/*.sh
export GISMON_TEST_DATABASE_URL=postgresql://gismon:test@localhost/gismon_test   # will be wiped
export GISMON_TEST_REDIS_URL=redis://localhost:6379/9                            # will be wiped
pytest                  # needs PostgreSQL 16 programs for the backup drills
tests/smoke.sh          # against the running stack: stops PostGIS, restores a dropped table
```

<details>
<summary>Directory tree</summary>

```text
├── compose.yaml              all services; profiles "demo" and "pitr"
├── .env.example              every setting
├── config/monitor.yml        nodes and checks
├── docker/
│   ├── app.Dockerfile        API and worker
│   ├── db.Dockerfile         PostGIS with the backup scripts
│   └── initdb/10-gismon.sh   login, database, extensions
├── src/gismon/
│   ├── config.py             settings and the configuration file
│   ├── probes.py             web, TLS, disk, backup and heartbeat checks
│   ├── pgchecks.py           PostgreSQL, bloat and index checks
│   ├── state.py              live state in Redis, incident rules
│   ├── worker.py             schedule, one active worker, writing of history
│   ├── store.py              history, SLA and tiles in PostGIS
│   ├── api.py  metrics.py  logs.py  cli.py
│   ├── sql/                  schema, bloat, indexes, availability, vector tile
│   └── static/               map page with MapLibre; loads nothing from other sites
├── scripts/                  backup, base backup, WAL archive, restore, restore test
├── edge/heartbeat.py         reporter for edge collectors
├── prometheus/               scrape configuration, alert rules and their tests
├── kaggle/                   simulator, notebook, dataset metadata
├── tests/
└── .github/workflows/ci.yml  lint, tests, image build, smoke test
```

</details>

## Limits

- Checks run from one place. A fault in the network there looks like many nodes going down at once.
- Alerts are shown in Prometheus. To get messages, add Alertmanager: see `prometheus/prometheus.yml`.
- `disk` sees only paths mounted into the worker. For other machines, use the heartbeat.
- Point-in-time restore does not support extra tablespaces.

## License

MIT. Map library: [MapLibre GL JS](https://maplibre.org) (BSD-3-Clause). Land outlines:
[Natural Earth](https://www.naturalearthdata.com) (public domain).
