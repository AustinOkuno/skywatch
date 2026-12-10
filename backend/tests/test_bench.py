"""``skywatch bench``: fast smoke run, CLI wiring and report helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skywatch import cli
from skywatch.bench import (
    REPORT_MARKER,
    BenchConfig,
    percentiles_us,
    render_report,
    run_bench,
    write_report,
)

TINY = BenchConfig(
    aircraft=8,
    vessels=5,
    minutes=3,
    seed=3,
    repeats=1,
    warmup=0,
    subscribers=3,
    memory_minutes=3,
)


def test_smoke_run_measures_every_stage() -> None:
    res = run_bench(TINY)
    assert res.workload["observations"] > 100
    assert res.parse["observations"] == res.workload["observations"]
    svc = res.service
    assert svc["observations"] == res.workload["observations"]
    assert svc["observations_per_s"] > 0
    assert svc["handle_us"]["n"] == svc["observations"]
    assert svc["writer"]["dropped_queue_full"] == 0
    # every accepted observation reached the (in-memory) store
    assert svc["writer"]["written"] == svc["writer"]["enqueued"]
    assert res.fanout is not None
    assert res.fanout["dropped_clients"] == 0
    assert res.fanout["enqueued_us"]["track"]["n"] > 0
    assert res.fanout["received_us"]["track"]["n"] > 0
    assert res.postgres is None
    assert res.memory is not None and res.memory["samples"]
    report = render_report(res, "skywatch bench (test)")
    assert "| Parse (real adapters) |" in report and report.endswith(REPORT_MARKER + "\n")
    json.dumps(res.to_dict(), default=str)


def test_percentiles_nearest_rank() -> None:
    p = percentiles_us([i * 1000 for i in range(1, 101)])  # 1..100 us
    assert (p["p50"], p["p95"], p["p99"], p["max"], p["n"]) == (50.0, 95.0, 99.0, 100.0, 100)
    assert percentiles_us([])["n"] == 0


def test_write_report_keeps_notes(tmp_path: Path) -> None:
    out = tmp_path / "PERF.md"
    write_report(out, f"old\n{REPORT_MARKER}\n")
    out.write_text(out.read_text() + "## Notes\nhand-written\n")
    write_report(out, f"new\n{REPORT_MARKER}\n")
    assert out.read_text() == f"new\n{REPORT_MARKER}\n## Notes\nhand-written\n"


@pytest.mark.parametrize("bad", [dict(repeats=0), dict(minutes=0), dict(aircraft=0, vessels=0)])
def test_config_validation(bad: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        BenchConfig(**bad)  # type: ignore[arg-type]


def test_cli_args_parse() -> None:
    args = cli.build_parser().parse_args(
        [
            "bench",
            *("--aircraft", "5", "--vessels", "4", "--minutes", "2.5", "--seed", "9"),
            *("--repeats", "2", "--warmup", "0", "--subscribers", "7", "--memory-minutes", "0"),
            *("--db", "postgresql+psycopg://x/y", "--out", "docs/P.md", "--json", "r.json"),
        ]
    )
    assert args.func is cli._cmd_bench
    assert (args.aircraft, args.vessels, args.minutes, args.seed) == (5, 4, 2.5, 9)
    assert (args.repeats, args.warmup, args.subscribers, args.memory_minutes) == (2, 0, 7, 0.0)
    assert args.db == "postgresql+psycopg://x/y"
    assert args.out == Path("docs/P.md") and args.json == Path("r.json")
    defaults = cli.build_parser().parse_args(["bench"])
    assert (defaults.aircraft, defaults.vessels, defaults.minutes) == (300, 200, 10.0)
    assert defaults.db is None and defaults.out is None


def test_cli_bench_runs_and_writes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out, js = tmp_path / "PERF.md", tmp_path / "bench.json"
    rc = cli.main(
        "bench --aircraft 4 --vessels 3 --minutes 2 --repeats 1 --warmup 0 --subscribers 2 "
        f"--memory-minutes 0 --out {out} --json {js}".split()
    )
    assert rc == 0
    assert "service:" in capsys.readouterr().out
    assert out.read_text().startswith("# Performance")
    assert json.loads(js.read_text())["memory"] is None


def test_cli_bench_rejects_bad_args(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["bench", "--repeats", "0"]) == 2
    assert "repeats" in capsys.readouterr().err
