"""Build the Kaggle dataset and notebook:  python kaggle/build.py [--run]

The notebook contains a copy of telemetry.py, so that it runs without this repository.
--run also executes it and keeps the output. tests/test_kaggle.py checks that the copy is current.
"""

import sys
from pathlib import Path

import nbformat
import telemetry
from nbformat.v4 import new_code_cell, new_markdown_cell, new_notebook

HERE = Path(__file__).parent
NOTEBOOK = HERE / "notebook.ipynb"


def md(text: str):
    return new_markdown_cell(text.strip())


def code(text: str):
    return new_code_cell(text.strip())


def cells() -> list:
    return [
        md("""
# GIS fleet telemetry: anomalies and SLA

Twelve nodes serve maps and features from eight regions. Each is checked every five minutes for
60 days, and the eight servers are backed up every night. This notebook asks three questions:

1. **What broke, and when?** Downtime, slow periods, and hours without data.
2. **Which detector would you trust?** Five of them, tuned on the first 30 days and scored on the
   last 30, which they have not seen.
3. **Did each node meet its service level?** And how much of its downtime budget is left?

**All data here is simulated.** The simulator plants every event and keeps the list, which is what
makes scoring possible. It also adds two things that look like trouble but are not: one-off
outliers, and lasting changes in latency after a deployment. Scores on your own logs will differ,
because real incidents are messier than planted ones.

The data has the same shape as the history that
[Cloud GIS Monitor](https://github.com/saeedkhanzeerak/cloud-gis-monitor) records.
"""),
        md("""
## The simulator and the detectors

All functions are in the next cell. Skip it on a first read.
"""),
        code((HERE / "telemetry.py").read_text()),
        code("""
import itertools
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from sklearn.ensemble import IsolationForest

BLUE, ORANGE, RED, GREY, INK, QUIET = "#257de0", "#f47230", "#ec4647", "#b4b4b4", "#191919", "#666666"
plt.rcParams.update({
    "figure.dpi": 110, "font.size": 10, "axes.spines.top": False, "axes.spines.right": False,
    "axes.edgecolor": GREY, "axes.titlelocation": "left", "axes.titleweight": "bold",
    "axes.labelcolor": QUIET, "text.color": INK, "xtick.color": QUIET, "ytick.color": QUIET,
    "legend.frameon": False,
})

# The attached dataset is this simulation with the default seed, so both give the same result.
found = sorted(Path("/kaggle/input").rglob("telemetry.csv")) if Path("/kaggle/input").exists() else []
if found:
    folder = found[0].parent
    telemetry = pd.read_csv(folder / "telemetry.csv", parse_dates=["ts"])
    backups = pd.read_csv(folder / "backups.csv", parse_dates=["started_at"])
    events = pd.read_csv(folder / "events.csv", parse_dates=["start", "end"])
else:
    telemetry, backups, events = simulate()

print(f"{len(telemetry):,} checks and {len(backups)} backups of {telemetry.node_id.nunique()} nodes")
telemetry.head()
"""),
        md("""
## 1. What broke, and when

An outage is two or more failed checks in a row. Planned maintenance is not an outage, and neither
is a gap in the data: there, nobody knows.
"""),
        code("""
down = outages(telemetry)
start, end = telemetry.ts.min(), telemetry.ts.max() + STEP
order = list(NODES.node_id[::-1])

fig, ax = plt.subplots(figsize=(11, 4.8))


def strip(frame, colour, label):
    for i, node in enumerate(order):
        part = frame[frame.node_id == node]
        # At least four hours wide, or a ten-minute outage would be invisible on this scale.
        spans = [(mdates.date2num(s), max(mdates.date2num(e) - mdates.date2num(s), 4 / 24))
                 for s, e in zip(part.start, part.end, strict=True)]
        ax.broken_barh(spans, (i - 0.36, 0.72), color=colour, label=label if i == 0 else None)


ax.hlines(range(len(order)), start, end, color="#e6e6e6", lw=10, zorder=0)
strip(events[events.kind == "no_data"], GREY, "No data")
strip(down, RED, "Outage")
ax.set_yticks(range(len(order)), order)
ax.set_xlim(start, end)
ax.xaxis.set_major_locator(mdates.DayLocator(interval=10))
ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
ax.tick_params(length=0)
ax.spines[["left", "bottom"]].set_visible(False)
ax.set_title("Outages and gaps per node, simulated data (bars widened to at least 4 hours)", pad=26)
ax.legend(ncols=2, loc="lower left", bbox_to_anchor=(0, 1), borderaxespad=0.2)
plt.show()

minutes = (down.end - down.start).dt.total_seconds() / 60
print(f"{len(down)} outages, {minutes.sum() / 60:.0f} hours in total. "
      f"Median {minutes.median():.0f} minutes, longest {minutes.max() / 60:.1f} hours.")
print("Check against the planted list:", score_events(down, events[events.kind == "downtime"]))
"""),
        md("""
Outages are the easy part: a failed check says so itself. The perfect score above only shows that
the code works. Slowness is harder, because nothing announces it.

## 2. Which detector would you trust?

Five ways to find latency spikes and slow drifts, from crude to careful:

| Detector | Idea |
|---|---|
| One limit | Alert above one fixed number of milliseconds, the same for all nodes |
| Per check | Compare each value with what is normal for that node and hour |
| Rolling, fixed | The same, with a 15-minute and a 6-hour median, so single outliers do not count |
| Rolling, adaptive | The same, after removing the node's own level of the past seven days |
| Isolation forest | Machine learning on the three adaptive scores |

Each one is tuned for the best F1 score on the first 30 days. The chart shows the last 30 days.
"""),
        code("""
def prepare(telemetry, events):
    split = telemetry.ts.min() + (telemetry.ts.max() + STEP - telemetry.ts.min()) / 2
    df = baseline(telemetry, split)
    for name in ("score", "score_adaptive"):
        df[f"{name}_fast"] = rolling(df, name, "15min")
        df[f"{name}_slow"] = rolling(df, name, "6h")
    slow = events[events.kind.isin(["latency_spike", "slow_drift"])]
    return df, split, slow[slow.end < split], slow[slow.start >= split]


def detectors(df, split):
    \"\"\"Name -> (rule, settings to try). A rule turns a setting into one flag per check.\"\"\"
    features = df[["score_adaptive", "score_adaptive_fast", "score_adaptive_slow"]]
    usable, train = features.notna().all(axis=1), df.ts < split
    forest = IsolationForest(n_estimators=200, random_state=0).fit(features[usable & train])
    odd = pd.Series(np.nan, index=df.index)
    odd[usable] = -forest.score_samples(features[usable])
    pairs = list(itertools.product([2, 2.5, 3, 3.5, 4, 5, 6], [1, 1.5, 2, 2.5, 3, 4, np.inf]))
    return {
        "One limit": (lambda g: df.latency_ms > g, [100, 150, 200, 300, 400, 600, 800, 1000]),
        "Per check": (lambda g: df.score > g, [2, 3, 4, 5, 6, 8, 10, 12]),
        "Rolling, fixed": (lambda g: (df.score_fast > g[0]) | (df.score_slow > g[1]), pairs),
        "Rolling, adaptive": (
            lambda g: (df.score_adaptive_fast > g[0]) | (df.score_adaptive_slow > g[1]), pairs),
        # Only values above normal: a forest finds unusually fast replies odd, too.
        "Isolation forest": (
            lambda g: (odd > g) & (df.score_adaptive_fast > 0),
            list(odd[train].quantile([0.95, 0.96, 0.97, 0.98, 0.985, 0.99, 0.995, 0.998]))),
    }


def compare(telemetry, events):
    df, split, tune_on, test_on = prepare(telemetry, events)
    early, late, rows, chosen = df.ts < split, df.ts >= split, {}, {}
    for name, (rule, settings) in detectors(df, split).items():
        f1 = {g: score_events(to_events(df[early], rule(g)[early]), tune_on)["f1"] for g in settings}
        best = max(f1, key=f1.get)
        chosen[name] = to_events(df, rule(best))
        rows[name] = {"setting": best, "f1_first_30_days": f1[best],
                      **score_events(to_events(df[late], rule(best)[late]), test_on)}
    return pd.DataFrame(rows).T, df, chosen


result, df, chosen = compare(telemetry, events)
numbers = result.drop(columns="setting").astype(float)
numbers.round(2)
"""),
        code("""
fig, ax = plt.subplots(figsize=(9, 3.4))
y = np.arange(len(numbers))[::-1]
ax.hlines(y, numbers.precision, numbers.recall, color="#dcdcdc", lw=3, zorder=1)
ax.scatter(numbers.precision, y, s=90, color=BLUE, zorder=2, label="Precision: alerts that were real")
ax.scatter(numbers.recall, y, s=90, color=ORANGE, zorder=2, label="Recall: events that were found")
for yi, f1 in zip(y, numbers.f1, strict=True):
    ax.text(1.03, yi, f"{f1:.2f}", va="center")
ax.text(1.03, len(y) - 0.45, "F1", color=QUIET, va="center")
ax.set_yticks(y, numbers.index)
ax.set(xlim=(0, 1), ylim=(-0.6, len(y) - 0.4))
ax.grid(axis="x", color="#ececec")
ax.set_axisbelow(True)
ax.tick_params(length=0)
ax.spines["left"].set_visible(False)
ax.set_title("Detectors on the 30 days they were not tuned on, simulated data", pad=28)
ax.legend(ncols=2, loc="lower left", bbox_to_anchor=(0, 1), borderaxespad=0.2)
plt.show()
"""),
        md("""
Compare `f1_first_30_days` with `f1` in the table. The gap is the price of a baseline that goes out
of date: after a deployment makes a node a little slower for good, a fixed baseline alerts forever.
The adaptive one learns the new level within a week.

One run could be luck. Here is the same comparison on five other simulated fleets:
"""),
        code("""
repeat = {seed: compare(*[part for i, part in enumerate(simulate(seed=seed)) if i != 1])[0].f1
          for seed in range(1, 6)}
repeat = pd.DataFrame(repeat).astype(float)
repeat.columns = [f"fleet {seed}" for seed in repeat]
repeat.assign(mean=repeat.mean(axis=1)).round(2)
"""),
        md("""
What an alert looks like in practice. The node and the week are picked by rule, not by eye: the
node with the longest drift in the last 30 days, two days either side. A few one-off outliers run
off the top of the chart. They raise no alert, which is the point of a rolling median.
"""),
        code("""
split = df.ts.min() + pd.Timedelta(days=30)
drifts = events[(events.kind == "slow_drift") & (events.start > split)]
drift = drifts.loc[(drifts.end - drifts.start).idxmax()]
lo, hi = drift.start - pd.Timedelta(days=2), drift.end + pd.Timedelta(days=2)
view = df[(df.node_id == drift.node_id) & df.ts.between(lo, hi)]
alerts = chosen["Rolling, adaptive"]
alerts = alerts[(alerts.node_id == drift.node_id) & (alerts.end > lo) & (alerts.start < hi)]
planted = events[(events.node_id == drift.node_id) & (events.end > lo) & (events.start < hi)
                 & events.kind.isin(["latency_spike", "slow_drift"])]

fig, ax = plt.subplots(figsize=(11, 3.8))
ax.plot(view.ts, view.latency_ms, color=BLUE, lw=0.9, label="Measured")
ax.plot(view.ts, view.adapted_ms, color=INK, lw=1.6, label="Normal for this hour")
top = view.latency_ms.quantile(0.99) * 1.35
for i, a in enumerate(alerts.itertuples()):
    ax.axvspan(a.start, a.end, color=ORANGE, alpha=0.3, lw=0, label=None if i else "Alert")
for i, e in enumerate(planted.itertuples()):
    ax.hlines(top * 0.97, e.start, e.end, color=RED, lw=5, label=None if i else "Planted event")
ax.set(xlim=(lo, hi), ylim=(0, top), ylabel="Latency, ms")
ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
ax.grid(axis="y", color="#ececec")
ax.set_title(f"{drift.node_id}: measured and normal latency, simulated data", pad=28)
ax.legend(ncols=4, loc="lower left", bbox_to_anchor=(0, 1), borderaxespad=0.2)
plt.show()
"""),
        md("""
## 3. Backups

A backup that takes longer each week is normal when the database grows. So each one is compared
with the node's previous 14, not with a fixed limit. The first five nights have too little history
to judge, and mild slowdowns can pass: both show up as misses below.
"""),
        code("""
checked = unusual_backups(backups)
names = {"backup_slow": ("Slow", ORANGE, "^"), "backup_small": ("Too small", BLUE, "v"),
         "backup_failed": ("Failed", RED, "X")}
servers = list(NODES.node_id[NODES.kind == "server"])
fig, axes = plt.subplots(2, 4, figsize=(11, 4.6), sharex=True)
for ax, node in zip(axes.flat, servers, strict=True):
    part = checked[checked.node_id == node]
    good = part[part.succeeded]
    ax.plot(good.started_at, good.minutes, color=GREY, lw=1.4)
    for kind, (label, colour, marker) in names.items():
        hit = part[part.problem == kind]
        ax.scatter(hit.started_at, hit.minutes, s=55, color=colour, marker=marker, zorder=3, label=label)
    ax.set_title(node, fontsize=10)
    ax.set_ylim(0)
    ax.xaxis.set_major_locator(mdates.MonthLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    ax.grid(axis="y", color="#ececec")
fig.supylabel("Backup time, minutes", color=QUIET, fontsize=10)
fig.suptitle("Nightly backups and the ones flagged, simulated data", x=0.01, ha="left", weight="bold")
handles, labels = axes.flat[0].get_legend_handles_labels()
fig.legend(handles, labels, ncols=3, loc="upper right")
fig.tight_layout()
plt.show()

key = ["node_id", "at", "kind"]
flagged = checked[checked.problem != ""].rename(columns={"started_at": "at", "problem": "kind"})
true = events[events.kind.str.startswith("backup")].rename(columns={"start": "at"})
both = flagged[key].merge(true[key], how="outer", indicator=True)._merge.value_counts()
print(f"Found {both['both']} of {len(true)} planted problems, with {both['left_only']} false alarms.")
"""),
        md("""
## 4. Did each node meet its service level?

The target is 99.5% availability. Over 60 days that allows about 7 hours of unplanned downtime,
the *error budget*. Planned maintenance does not use it up. Time without data is left out as well,
and shown as coverage, because a monitor that was off must not count as uptime.
"""),
        code("""
TARGET = 99.5
level = sla(telemetry, TARGET)
fig, ax = plt.subplots(figsize=(9, 4.4))
y = np.arange(len(level))[::-1]
over = level.budget_used_pct > 100
ax.barh(y, level.budget_used_pct, height=0.62, color=np.where(over, RED, BLUE))
ax.axvline(100, color=INK, lw=1.2)
ax.text(100, len(y) - 0.35, " whole budget", va="bottom", color=QUIET)
for yi, row in zip(y, level.itertuples(), strict=True):
    ax.text(1.02, yi, f"{row.availability_pct:.2f}%", va="center", transform=ax.get_yaxis_transform())
ax.text(1.02, len(y) - 0.35, "Availability", color=QUIET, va="bottom", transform=ax.get_yaxis_transform())
ax.set_yticks(y, level.node_id)
ax.set(xlim=(0, level.budget_used_pct.max() * 1.03), xlabel="Error budget used, %")
ax.tick_params(length=0)
ax.spines["left"].set_visible(False)
ax.set_title(f"Downtime budget used, for a {TARGET}% target, simulated data", pad=18)
plt.show()

print(f"{(~over).sum()} of {len(level)} nodes met the target.")
level.round(2)
"""),
        code("""
# How often does each kind of node fail, and for how long?
kinds = NODES.set_index("node_id").kind
per_kind = down.assign(kind=down.node_id.map(kinds), minutes=(down.end - down.start).dt.total_seconds() / 60)
days = (telemetry.ts.max() - telemetry.ts.min()) / pd.Timedelta(days=1)
summary = per_kind.groupby("kind").agg(outages=("minutes", "size"), mean_repair_min=("minutes", "mean"))
summary["days_between_outages"] = days * kinds.value_counts() / summary.outages
summary.round(1)
"""),
        md("""
## What to take from this

* **Use a baseline per node and hour, and let it adapt.** On all six simulated fleets this simple rule
  did better than an isolation forest that was given the same three scores.
* **Alert on a short rolling median, not on single checks.** It costs about five minutes of delay
  and removes most false alarms.
* **Score events, not samples, on a period the detector has not seen.** The same detector looks
  better on the days that it was tuned on.
* **Report coverage next to availability.** Otherwise a dead monitor looks like a perfect service.

To try this on your own logs, load a table with the columns `ts`, `node_id`, `region`, `kind`,
`status` and `latency_ms`, and start at section 1. Without a list of known incidents you cannot
score detectors, but everything else works.
"""),
    ]


def build() -> nbformat.NotebookNode:
    notebook = new_notebook(cells=cells())
    # Fixed ids, so that a rebuild without changes gives the same file.
    for i, cell in enumerate(notebook.cells):
        cell.id = f"cell-{i:02}"
    notebook.metadata = {
        "kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"},
        "language_info": {"name": "python"},
    }
    return notebook


def write_dataset(folder: Path) -> None:
    for name, frame in zip(("telemetry", "backups", "events"), telemetry.simulate(), strict=True):
        frame.to_csv(folder / f"{name}.csv", index=False)


if __name__ == "__main__":
    write_dataset(HERE / "dataset")
    notebook = build()
    if "--run" in sys.argv:
        from nbclient import NotebookClient

        NotebookClient(notebook, timeout=900, kernel_name="python3").execute()
    nbformat.write(notebook, NOTEBOOK)
    print("written:", NOTEBOOK)
