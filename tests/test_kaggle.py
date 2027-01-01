"""The simulator, the detectors and the notebook."""

import json
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
nbformat = pytest.importorskip("nbformat")

import telemetry as t  # noqa: E402

KAGGLE = Path(__file__).parents[1] / "kaggle"


@pytest.fixture(scope="module")
def data():
    return t.simulate(days=30, seed=5)


def events(*rows):
    return pd.DataFrame(
        [(n, pd.Timestamp(a), pd.Timestamp(b)) for n, a, b in rows],
        columns=["node_id", "start", "end"],
    )


def test_same_seed_same_data(data):
    for a, b in zip(data, t.simulate(days=30, seed=5), strict=True):
        pd.testing.assert_frame_equal(a, b)
    assert not data[0].equals(t.simulate(days=30, seed=6)[0])


def test_answer_key_matches_the_data(data):
    checks, _, planted = data
    down = checks[checks.status == "down"]
    assert down.latency_ms.isna().all()
    total = 0
    for e in planted[planted.kind == "downtime"].itertuples():
        total += len(down[(down.node_id == e.node_id) & down.ts.between(e.start, e.end - t.STEP)])
        assert (e.end - e.start) / t.STEP >= 3
    assert total == len(down)
    for e in planted[planted.kind == "no_data"].itertuples():
        hole = (checks.node_id == e.node_id) & checks.ts.between(e.start, e.end - t.STEP)
        assert not hole.any()


def test_outages_are_found_exactly(data):
    checks, _, planted = data
    found = t.outages(checks)
    true = planted[planted.kind == "downtime"][["node_id", "start", "end"]]
    order = ["node_id", "start"]
    pd.testing.assert_frame_equal(
        found.sort_values(order, ignore_index=True),
        true.sort_values(order, ignore_index=True),
        check_dtype=False,  # microseconds or nanoseconds, depending on the pandas version
    )


def test_scoring():
    truth = events(("a", "2027-01-01 10:00", "2027-01-01 11:00"), ("a", "2027-01-02", "2027-01-03"))
    found = events(
        ("a", "2027-01-01 10:20", "2027-01-01 10:30"),
        ("a", "2027-01-01 10:50", "2027-01-01 11:10"),  # the same event again: right, found once
        ("b", "2027-01-02 01:00", "2027-01-02 02:00"),  # another node
        ("a", "2027-01-01 11:10", "2027-01-01 11:20"),  # after the end
    )
    s = t.score_events(found, truth)
    assert (s["precision"], s["recall"], s["median_delay_min"]) == (0.5, 0.5, 20)
    assert t.score_events(found.head(0), truth)["f1"] == 0


def test_adaptive_score_uses_only_the_past(data):
    """Changing the future must not change a score, or the test results would be too good."""
    checks = data[0]
    split, later = checks.ts.min() + pd.Timedelta(days=15), pd.Timedelta(days=20)
    cut = checks.ts.min() + later
    changed = checks.copy()
    changed.loc[changed.ts >= cut, "latency_ms"] *= 50
    a, b = t.baseline(checks, split), t.baseline(changed, split)
    for column in ("score", "score_adaptive"):
        pd.testing.assert_series_equal(a[column][a.ts < cut], b[column][b.ts < cut])
        fast = [t.rolling(x, column, "6h")[x.ts < cut] for x in (a, b)]
        pd.testing.assert_series_equal(*fast)


def test_sla_leaves_out_planned_work_and_gaps():
    ts = pd.date_range("2027-01-01", periods=288, freq=t.STEP, tz="UTC")
    frame = pd.DataFrame(
        {"ts": ts, "node_id": "n", "region": "r", "kind": "server", "status": "up"}
    )
    frame.loc[0:11, "status"] = "maintenance"
    frame.loc[20:25, "status"] = "down"
    row = t.sla(frame.drop(index=range(100, 144)), target=95).iloc[0]
    assert row.downtime_min == 30
    assert row.planned_min == 60
    assert row.availability_pct == pytest.approx(100 * (1 - 6 / 232))
    assert row.coverage_pct == pytest.approx(100 * 244 / 288)
    assert row.budget_used_pct == pytest.approx((100 * 6 / 232) / 5 * 100)


def test_steady_growth_of_backups_is_not_flagged():
    days = pd.date_range("2027-01-01", periods=60, tz="UTC")
    size = [100 * 1.01**d for d in range(60)]
    frame = pd.DataFrame({"node_id": "n", "started_at": days, "minutes": size, "size_gb": size})
    frame["succeeded"] = True
    assert not t.unusual_backups(frame).problem.any()
    frame.loc[40, "minutes"] *= 2
    frame.loc[50, "size_gb"] *= 0.5
    found = t.unusual_backups(frame).problem
    assert dict(found[found != ""]) == {40: "backup_slow", 50: "backup_small"}


def test_notebook_is_current_and_was_run():
    import build

    saved = nbformat.read(KAGGLE / "notebook.ipynb", as_version=4)
    assert [c.source for c in saved.cells] == [c.source for c in build.build().cells], (
        "run: python kaggle/build.py --run"
    )
    for cell in saved.cells:
        if cell.cell_type == "code":
            assert cell.execution_count
            assert not [o for o in cell.outputs if o.output_type == "error"]


def test_metadata_fits_the_files():
    kernel = json.loads((KAGGLE / "kernel-metadata.json").read_text())
    dataset = json.loads((KAGGLE / "dataset/dataset-metadata.json").read_text())
    assert kernel["dataset_sources"] == [dataset["id"]]
    assert (KAGGLE / kernel["code_file"]).exists()
    # Kaggle refuses other lengths.
    assert 6 <= len(dataset["title"]) <= 50
    assert 20 <= len(dataset["subtitle"]) <= 80
    assert 5 <= len(kernel["title"]) <= 50
