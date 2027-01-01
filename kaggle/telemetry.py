"""Simulated telemetry of a multi-region GIS fleet, and ways to find what went wrong in it.

Nothing here is measured. Every event is planted by `simulate`, which also returns the list of
events, so that a detector can be scored.
"""

import numpy as np
import pandas as pd

STEP = pd.Timedelta(minutes=5)
NODES = pd.DataFrame(
    [
        ("fra-postgis", "eu-central", "server", 1, 9),
        ("fra-tiles", "eu-central", "server", 1, 45),
        ("iad-features", "us-east", "server", -5, 110),
        ("iad-tiles", "us-east", "server", -5, 60),
        ("sin-features", "ap-southeast", "server", 8, 130),
        ("sin-tiles", "ap-southeast", "server", 8, 70),
        ("dxb-gateway", "me-south", "server", 4, 90),
        ("gru-features", "sa-east", "server", -3, 150),
        ("edge-nairobi", "af-east", "edge", 3, 260),
        ("edge-islamabad", "ap-south", "edge", 5, 210),
        ("edge-denver", "us-west", "edge", -7, 180),
        ("edge-perth", "ap-southeast", "edge", 8, 300),
    ],
    columns=["node_id", "region", "kind", "utc_offset", "base_ms"],
)


# ---------- simulation ----------


def simulate(days: int = 60, seed: int = 2027, start: str = "2026-10-01"):
    """Return (telemetry, backups, events). The same arguments always give the same data."""
    rng = np.random.default_rng(seed)
    ts = pd.date_range(start, periods=days * 288, freq=STEP, tz="UTC")
    frames, events = [], []
    for node in NODES.itertuples():
        latency = _normal_latency(rng, ts, node)
        status = np.full(len(ts), "up", dtype=object)
        seen = np.ones(len(ts), dtype=bool)
        taken = np.zeros(len(ts), dtype=bool)

        def plant(kind, count, steps, node=node, taken=taken):
            """Pick free windows, so that two events never overlap on one node."""
            for _ in range(count):
                for _ in range(100):
                    n = int(rng.integers(*steps))
                    i = int(rng.integers(0, len(ts) - n))
                    if not taken[max(0, i - 36) : i + n + 36].any():
                        taken[i : i + n] = True
                        events.append((kind, node.node_id, ts[i], ts[i] + n * STEP))
                        yield i, n
                        break

        if node.kind == "server":  # planned work, Sundays at 02:00 local time
            local = ts + pd.Timedelta(hours=node.utc_offset)
            window = (local.day_of_week == 6) & (local.hour == 2) & (local.minute < 30)
            status[window], taken[window] = "maintenance", True
        edge = node.kind == "edge"
        for i, n in plant("downtime", rng.poisson((7 if edge else 3) * days / 60), (3, 60)):
            status[i : i + n] = "down"
        for i, n in plant("latency_spike", rng.poisson(9 * days / 60), (3, 24)):
            latency[i : i + n] *= np.exp(rng.uniform(np.log(1.25), np.log(4)))
        for i, n in plant("slow_drift", rng.poisson(2 * days / 60), (144, 432)):
            latency[i : i + n] *= np.linspace(1, rng.uniform(1.25, 2), n)
        for i, n in plant("no_data", rng.poisson((6 if edge else 1) * days / 60), (4, 48)):
            seen[i : i + n] = False

        frame = pd.DataFrame(
            {
                "ts": ts,
                "node_id": node.node_id,
                "region": node.region,
                "kind": node.kind,
                "status": status,
                "latency_ms": np.where(status == "up", latency, np.nan).round(1),
            }
        )
        frames.append(frame[seen])
    telemetry = pd.concat(frames, ignore_index=True)
    backups, backup_events = _backups(rng, ts[0], days)
    columns = ["kind", "node_id", "start", "end"]
    found = pd.DataFrame(events + backup_events, columns=columns)
    return telemetry, backups, found.sort_values(["start", "node_id"], ignore_index=True)


def _normal_latency(rng, ts, node) -> np.ndarray:
    """Daily and weekly rhythm, noise that lingers, and two things that look like trouble but
    are not: one-off outliers, and lasting shifts in level after a deployment."""
    local = ts + pd.Timedelta(hours=node.utc_offset)
    hour = local.hour + local.minute / 60
    busy = np.exp(-(((hour - 13.5) / 4) ** 2)) * np.where(local.day_of_week < 5, 1, 0.35)
    shocks = rng.standard_t(4, len(ts)) * 0.05
    noise = pd.Series(shocks).ewm(alpha=0.15).mean().to_numpy() * 3
    for i in rng.integers(0, len(ts), rng.poisson(2)):
        noise[i:] += rng.normal(0, 0.15)
    latency = node.base_ms * (1 + 0.8 * busy) * np.exp(noise)
    outlier = rng.random(len(ts)) < 0.004
    return np.where(outlier, latency * rng.uniform(2, 8, len(ts)), latency)


def _backups(rng, start, days):
    """One dump per server per night. Databases grow, so a slow creep in time is normal."""
    rows, events = [], []
    for node in NODES[NODES.kind == "server"].itertuples():
        size, rate = rng.uniform(20, 200), rng.uniform(0.25, 0.6)
        growth = rng.uniform(1.001, 1.006)
        odd = dict(zip(rng.choice(days, 4, replace=False), rng.permutation(4), strict=True))
        for day in range(days):
            size *= growth * rng.normal(1, 0.002)
            began = start + pd.Timedelta(days=day, hours=2, minutes=float(rng.uniform(0, 4)))
            minutes, stored, ok = size * rate * rng.lognormal(0, 0.06), size, True
            kind = {0: "backup_slow", 1: "backup_failed", 2: "backup_small"}.get(odd.get(day))
            if kind == "backup_slow":
                minutes *= rng.uniform(1.7, 3.5)
            elif kind == "backup_failed":
                minutes, stored, ok = minutes * rng.uniform(0.05, 0.9), 0.0, False
            elif kind == "backup_small":
                fraction = rng.uniform(0.3, 0.7)
                minutes, stored = minutes * fraction, size * fraction
            if kind:
                events.append((kind, node.node_id, began, began + pd.Timedelta(minutes=minutes)))
            rows.append((node.node_id, node.region, began, round(minutes, 1), round(stored, 1), ok))
    columns = ["node_id", "region", "started_at", "minutes", "size_gb", "succeeded"]
    return pd.DataFrame(rows, columns=columns), events


# ---------- detection ----------


def baseline(telemetry: pd.DataFrame, train_end: pd.Timestamp) -> pd.DataFrame:
    """Add `expected_ms`, and two scores for how unusual each value is.

    The expectation is the median for each node, hour, and weekday or weekend, learned before
    `train_end`. Medians are not pulled up by the anomalies in the training period. The scores
    are robust standard deviations of log(latency / expected), so they compare across nodes:

    * `score` uses that fixed expectation.
    * `score_adaptive` first removes the node's median level over the previous seven days, so a
      lasting shift after a deployment stops raising alerts. It uses past values only.
    """
    df = telemetry.sort_values(["node_id", "ts"], ignore_index=True)
    train = df.ts < train_end
    season = [df.node_id, df.ts.dt.hour.rename("h"), (df.ts.dt.day_of_week >= 5).rename("w")]
    df["expected_ms"] = df.latency_ms.where(train).groupby(season).transform("median")
    df["ratio"] = np.log(df.latency_ms / df.expected_ms)

    def robust_z(values: pd.Series) -> pd.Series:
        past = values.where(train)
        centre = past.groupby(df.node_id).transform("median")
        spread = (past - centre).abs().groupby(df.node_id).transform("median") * 1.4826
        return (values - centre) / spread

    level = rolling(df, "ratio", "7D", min_periods=288, closed="left").fillna(0)
    df["adapted_ms"] = df.expected_ms * np.exp(level)
    df["score"] = robust_z(df.ratio)
    df["score_adaptive"] = robust_z(df.ratio - level)
    return df


def rolling(df: pd.DataFrame, column: str, window: str, **options) -> pd.Series:
    """Median over the last `window`, per node. One-off outliers do not move a median."""
    out = df.set_index("ts").groupby("node_id")[column].rolling(window, **options).median()
    return pd.Series(out.to_numpy(), index=df.index)


def to_events(df: pd.DataFrame, flag: pd.Series, join: str = "20min") -> pd.DataFrame:
    """Merge flagged samples of a node into events, bridging gaps of up to `join`."""
    hit = df.loc[flag.fillna(False).astype(bool), ["node_id", "ts"]]
    new = (hit.node_id != hit.node_id.shift()) | (hit.ts.diff() > pd.Timedelta(join))
    grouped = hit.groupby(new.cumsum())
    return pd.DataFrame(
        {
            "node_id": grouped.node_id.first(),
            "start": grouped.ts.min(),
            "end": grouped.ts.max() + STEP,
        }
    ).reset_index(drop=True)


def score_events(found: pd.DataFrame, truth: pd.DataFrame) -> dict:
    """Event-level precision, recall and F1, and the median delay until detection.

    An event counts as found when any alert overlaps it, and an alert as right when it overlaps
    any event. Counting samples instead would let one long event hide many missed short ones.
    """
    hits, right, delays = 0, np.zeros(len(found), dtype=bool), []
    for e in truth.itertuples():
        overlap = (
            (found.node_id == e.node_id) & (found.start < e.end) & (found.end > e.start)
        ).to_numpy()
        right |= overlap
        if overlap.any():
            hits += 1
            first = max(found.start[overlap].min(), e.start)
            delays.append((first - e.start).total_seconds() / 60)
    precision = right.mean() if len(found) else 0.0
    recall = hits / len(truth) if len(truth) else 0.0
    return {
        "alerts": len(found),
        "precision": float(precision),
        "recall": recall,
        "f1": float(2 * precision * recall / (precision + recall)) if precision + recall else 0.0,
        "median_delay_min": float(np.median(delays)) if delays else float("nan"),
    }


def outages(telemetry: pd.DataFrame, samples: int = 2) -> pd.DataFrame:
    """Runs of at least `samples` failed checks. Planned maintenance does not count."""
    df = telemetry.sort_values(["node_id", "ts"], ignore_index=True)
    found = to_events(df, df.status == "down", join=str(STEP * 1.5))
    return found[(found.end - found.start) >= samples * STEP].reset_index(drop=True)


def unusual_backups(backups: pd.DataFrame, limit: float = 5, history: int = 14) -> pd.DataFrame:
    """Compare each backup with the same node's previous ones, so steady growth is not flagged."""
    df = backups.sort_values(["node_id", "started_at"], ignore_index=True)
    good = df.succeeded

    def against_history(values: pd.Series) -> pd.Series:
        log = np.log(values.where(good))
        past = log.groupby(df.node_id).shift()
        window = past.groupby(df.node_id).rolling(history, min_periods=5)
        median = window.median().reset_index(level=0, drop=True)
        # A fixed floor: a very regular past must not turn a 2% change into an alarm.
        q = window.quantile(0.75) - window.quantile(0.25)
        spread = (q.reset_index(level=0, drop=True) / 1.349).clip(lower=0.05)
        return (log - median) / spread

    df["time_score"] = against_history(df.minutes)
    df["size_score"] = against_history(df.size_gb)
    df["problem"] = np.select(
        [~good, df.size_score < -limit, df.time_score > limit],
        ["backup_failed", "backup_small", "backup_slow"],
        default="",
    )
    return df


# ---------- service level ----------


def sla(telemetry: pd.DataFrame, target: float = 99.5) -> pd.DataFrame:
    """Availability per node. Planned work and time without data are left out, and reported."""
    days = (telemetry.ts.max() - telemetry.ts.min() + STEP) / pd.Timedelta(days=1)
    expected = days * (pd.Timedelta(days=1) / STEP)
    counts = telemetry.groupby(["node_id", "region", "kind", "status"]).size().unstack(fill_value=0)
    out = pd.DataFrame(index=counts.index)
    measured = counts.up + counts.down
    out["availability_pct"] = 100 * counts.up / measured
    out["downtime_min"] = counts.down * (STEP / pd.Timedelta(minutes=1))
    out["planned_min"] = counts.maintenance * (STEP / pd.Timedelta(minutes=1))
    out["coverage_pct"] = 100 * (measured + counts.maintenance) / expected
    out["budget_used_pct"] = 100 * (100 - out.availability_pct) / (100 - target)
    return out.reset_index().sort_values("availability_pct", ignore_index=True)
