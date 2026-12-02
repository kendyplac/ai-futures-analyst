"""Stage 13.5: planned historical collection - plan validation and hard caps, dry run from stored data (no
network), per-item progress, partial failure, interruption and resume (finished items are not fetched again),
completed runs immutable, gap report after each item, the CLI, and the read-only research API with CLI parity. The
executors are fakes: no network."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import app.research.__main__ as cli
from app.database import get_engine
from app.main import app
from app.research.collect import (
    CollectionRepository,
    Item,
    PlanError,
    build_plan,
    dry_run,
    execute,
)
from tests.signals_helpers import AS_OF, SYM, seed_candles

NOW = AS_OF + timedelta(minutes=5)


class Clock:
    def __init__(self, start=NOW):
        self.now = start

    def __call__(self):
        value = self.now
        self.now += timedelta(seconds=1)
        return value


def fakes(calls, fail=(), interrupt=()):
    def run(item, now):
        calls.append((item.dataset, item.symbol, item.series))
        if (item.dataset, item.series) in interrupt:
            raise KeyboardInterrupt
        if (item.dataset, item.series) in fail:
            return {"inserted": 0, "error": "network: timeout"}
        return {"inserted": 7}

    return {"candles": run, "open_interest": run, "funding": run, "long_short": run}


def test_plan_validation_and_caps():
    items, limits = build_plan(symbols=[SYM], candles={"15m": 100, "1h": 160}, open_interest={"4H": 90},
                               funding_days=90, long_short={"1H": 60})
    assert [(i.dataset, i.series, i.days) for i in items] == [("candles", "15m", 100), ("candles", "1h", 160),
                                                              ("open_interest", "4H", 90), ("funding", None, 90),
                                                              ("long_short", "1H", 60)]
    assert limits == {"max_items": 40, "max_estimated_requests": 3000}
    for bad, msg in (({"candles": {"5m": 91}}, "1..90"), ({"candles": {"30m": 5}}, "candle timeframe"),
                     ({"open_interest": {"2H": 5}}, "open-interest period"), ({"long_short": {"4H": 5}}, "no 4H"),
                     ({"funding_days": 400}, "1..366"), ({}, "empty")):
        with pytest.raises(PlanError, match=msg):
            build_plan(symbols=[SYM], **bad)
    with pytest.raises(PlanError, match="max_items"):
        build_plan(symbols=[SYM], candles={"15m": 10, "1h": 10}, limits={"max_items": 1})


def test_dry_run_estimates_from_what_is_stored(engine):
    seed_candles(engine, 6.0)  # 900 hourly candles ending at AS_OF
    items, limits = build_plan(symbols=[SYM], candles={"1h": 30}, open_interest={"1H": 10})
    plan = dry_run(engine, items, limits, now=NOW)
    candles, oi = plan["items"]
    assert candles["stored"] == 30 * 24 and candles["missing_in_window"] == 0 and candles["estimated_requests"] == 0
    assert oi["stored"] == 0 and oi["missing_in_window"] == 240 and oi["estimated_requests"] == 3
    assert plan["dry_run"] and plan["estimated_requests"] == 3 and plan["within_limits"]


def test_dry_run_counts_only_the_collected_series(engine):
    """Several long/short sources share a period: only the one the collector writes ("accounts") counts."""
    from app.derivatives.long_short import series_source
    from app.derivatives.repository import DerivativesRepository
    from tests.test_derivatives_horizon_api import ls_bar

    ends = [AS_OF - timedelta(hours=h) for h in range(5)]
    DerivativesRepository(engine).save([ls_bar(t, "1.5") for t in ends] +
                                       [ls_bar(t, "1.5", dataset="top_accounts") for t in ends])
    items, limits = build_plan(symbols=[SYM], long_short={"1H": 1})
    row = dry_run(engine, items, limits, now=NOW)["items"][0]
    assert row["stored"] == 5 and row["stored"] <= row["expected_in_window"] + 1
    assert series_source("accounts", "1H") != series_source("top_accounts", "1H")


def test_execution_progress_failure_and_gap_report(engine):
    seed_candles(engine, 6.0)
    repo = CollectionRepository(engine)
    items, limits = build_plan(symbols=[SYM], candles={"1h": 10}, open_interest={"1H": 5}, funding_days=3)
    rid = repo.create(now=NOW, exchange="okx", items=items, limits=limits, source={"test": True})
    calls = []
    out = execute(engine, rid, executors=fakes(calls, fail={("open_interest", "1H")}), clock=Clock())
    assert out["status"] == "partial" and (out["done"], out["failed"], out["pending"]) == (2, 1, 0)
    first = out["items"][0]
    assert first["inserted"] == 7 and "MarketDataService" in first["source"]
    assert first["gaps_after"]["missing_in_window"] == 0 and first["gaps_after"]["stored"] == 240
    assert out["items"][1]["error"] == "network: timeout" and out["resumable"]
    calls.clear()
    repo.reopen(rid, now=NOW)
    again = execute(engine, rid, executors=fakes(calls), clock=Clock())
    assert calls == [("open_interest", SYM, "1H")]  # only the failed item is fetched again
    assert again["status"] == "completed" and not again["resumable"]
    with pytest.raises(RuntimeError, match="cannot be resumed"):
        repo.reopen(rid, now=NOW)
    with pytest.raises(RuntimeError, match="never modified"):
        repo.save_progress(rid, [], now=NOW)


def test_interruption_is_resumable(engine):
    repo = CollectionRepository(engine)
    items, limits = build_plan(symbols=[SYM], candles={"1h": 2, "4h": 2}, funding_days=2)
    rid = repo.create(now=NOW, exchange="okx", items=items, limits=limits, source={})
    calls = []
    with pytest.raises(KeyboardInterrupt):
        execute(engine, rid, executors=fakes(calls, interrupt={("candles", "4h")}), clock=Clock())
    r = repo.get(rid)
    assert r.status == "interrupted" and [p["status"] for p in r.progress] == ["done", "pending", "pending"]
    calls.clear()
    repo.reopen(rid, now=NOW)
    out = execute(engine, rid, executors=fakes(calls), clock=Clock())
    assert calls == [("candles", SYM, "4h"), ("funding", SYM, None)] and out["status"] == "completed"


def test_all_items_failing_is_failed(engine):
    repo = CollectionRepository(engine)
    items, limits = build_plan(symbols=[SYM], funding_days=2)
    rid = repo.create(now=NOW, exchange="okx", items=items, limits=limits, source={})

    def boom(item, now):
        raise RuntimeError("exchange down")

    out = execute(engine, rid, executors={"funding": boom}, clock=Clock())
    assert out["status"] == "failed" and "RuntimeError: exchange down" in out["items"][0]["error"]


def test_item_windows():
    start, end = Item("candles", SYM, "1h", 10).window(NOW)
    assert end - start == timedelta(days=10) and end == NOW


# ------------------------------------------------------------------ CLI and API


@pytest.fixture
def client(engine, monkeypatch):
    from tests.signals_helpers import settings

    s = settings(derivatives_enabled=True)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.engine = engine
    yield c
    app.dependency_overrides.clear()


def test_cli_collect_dry_run_run_and_resume(client, capsys):
    seed_candles(client.engine, 6.0)
    argv = ["collect", "--symbols", SYM, "--candles", "1h=10", "--open-interest", "1H=5", "--dry-run"]
    assert cli.main(argv, engine=client.engine, clock=Clock()) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] and len(plan["items"]) == 2
    assert CollectionRepository(client.engine).runs() == []  # a dry run stores nothing
    calls = []
    argv = ["collect", "--symbols", SYM, "--candles", "1h=10", "--open-interest", "1H=5"]
    assert cli.main(argv, engine=client.engine, clock=Clock(), executors=fakes(calls, fail={("open_interest", "1H")})) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "partial"
    calls.clear()
    assert cli.main(["collect", "--resume", str(out["id"])], engine=client.engine, clock=Clock(),
                    executors=fakes(calls)) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed" and len(calls) == 1
    assert cli.main(["collect", "--resume", "999"], engine=client.engine) == 2
    assert cli.main(["collect", "--symbols", SYM, "--candles", "5m=500"], engine=client.engine) == 2
    budget = ["collect", "--symbols", SYM, "--open-interest", "1H=60", "--max-requests", "1"]
    assert cli.main(budget, engine=client.engine, clock=Clock(), executors=fakes([])) == 2


def test_cli_interrupt_exit_code(client, capsys):
    argv = ["collect", "--symbols", SYM, "--candles", "1h=2"]
    assert cli.main(argv, engine=client.engine, clock=Clock(), executors=fakes([], interrupt={("candles", "1h")})) == 130
    assert "--resume" in capsys.readouterr().err


def test_api_and_cli_parity(client, capsys):
    seed_candles(client.engine, 6.0)
    calls = []
    cli.main(["collect", "--symbols", SYM, "--candles", "1h=3"], engine=client.engine, clock=Clock(),
             executors=fakes(calls))
    rid = json.loads(capsys.readouterr().out)["id"]
    cases = [(["collections"], "/research/collections", {}), (["collection", str(rid)], f"/research/collections/{rid}", {}),
             (["protocol"], "/research/protocol", {}), (["list"], "/research/experiments", {})]
    for argv, path, params in cases:
        assert cli.main(argv, engine=client.engine) == 0, argv
        out = json.loads(capsys.readouterr().out)
        r = client.get(path, params=params)
        assert r.status_code == 200 and r.json() == out, argv
    r = client.get("/research/coverage", params={"symbols": SYM})
    assert r.status_code == 200 and r.json()["candles"][2]["timeframe"] == "1h"
    assert client.get("/research/oi-4h-check", params={"symbol": SYM, "days": 2}).json()["used_by_signals"] is False
    for path, params, status in (("/research/collections/999", {}, 404), ("/research/experiments/999", {}, 404),
                                 ("/research/coverage", {"symbols": "BTCUSDT"}, 422),
                                 ("/research/factors/999", {}, 404),
                                 ("/research/oi-4h-check", {"days": 0}, 422)):
        assert client.get(path, params=params).status_code == status, path


def test_the_research_api_is_read_only():
    paths = app.openapi()["paths"]
    research = {p: set(ops) for p, ops in paths.items() if p.startswith("/research")}
    # 8 Stage 13.5 routes + /research/instruments and /research/readiness (Stage 14.1), all GET
    assert len(research) == 10 and all(ops == {"get"} for ops in research.values())


def test_cli_coverage_and_oi_check(client, capsys):
    seed_candles(client.engine, 6.0)
    assert cli.main(["coverage", "--symbols", SYM, "--summary"], engine=client.engine, clock=lambda: NOW) == 0
    rows = json.loads(capsys.readouterr().out)
    assert any(r["series"] == "1h" and r["rows"] == 900 for r in rows)
    assert cli.main(["oi-check", "--symbol", SYM, "--days", "3"], engine=client.engine, clock=lambda: NOW) == 0
    assert json.loads(capsys.readouterr().out)["derived_bars"] == 0  # no 1H open interest stored: nothing derived
    assert cli.main(["oi-check", "--symbol", "BTCUSDT"], engine=client.engine) == 2


def test_migration_0012_upgrade_and_downgrade(tmp_path):
    from pathlib import Path

    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from alembic import command

    root = Path(__file__).resolve().parents[1]
    url = f"sqlite:///{tmp_path / 'm.db'}"
    c = Config(str(root / "alembic.ini"))
    c.set_main_option("script_location", str(root / "alembic"))
    c.attributes["sqlalchemy_url"] = url
    command.upgrade(c, "0011")
    before = set(inspect(create_engine(url)).get_table_names())
    command.upgrade(c, "0012")
    assert set(inspect(create_engine(url)).get_table_names()) - before == {"collection_runs", "research_experiments"}
    command.downgrade(c, "0011")
    assert set(inspect(create_engine(url)).get_table_names()) == before


def test_timestamps_are_utc(engine):
    seed_candles(engine, 6.0)
    items, limits = build_plan(symbols=[SYM], candles={"1h": 2})
    plan = dry_run(engine, items, limits, now=NOW)
    assert plan["items"][0]["last"].tzinfo is not None and plan["items"][0]["last"].utcoffset() == timedelta(0)
    assert datetime.now(UTC).tzinfo is UTC


def test_default_executors_accept_list_and_single_reports(engine, monkeypatch):
    """The derivatives collectors return a list of reports (open interest, funding) or ONE run report (long/short)."""
    from dataclasses import dataclass, field
    from typing import ClassVar

    import app.derivatives.funding as funding_mod
    import app.derivatives.long_short as ls_mod
    import app.market_data.exchange as exchange_mod
    from app.research.collect import default_executors
    from tests.signals_helpers import settings

    @dataclass
    class Save:
        inserted: int

    @dataclass
    class Report:
        save: Save
        error: str | None = None
        stopped: str | None = None
        details: list = field(default_factory=list)

    class FakeCollector:
        def __init__(self, *a, **k):
            pass

        def backfill(self, *a, **k):
            return self.result

    class FakeLS(FakeCollector):
        result = Report(Save(5), details=[{"inserted": 2}])

    class FakeFunding(FakeCollector):
        result: ClassVar[list] = [Report(Save(3)), Report(Save(4), error="timeout")]

    monkeypatch.setattr(ls_mod, "LongShortCollector", FakeLS)
    monkeypatch.setattr(funding_mod, "FundingCollector", FakeFunding)
    monkeypatch.setattr(exchange_mod, "create_adapter", lambda *a, **k: object())
    ex = default_executors(engine, settings())
    assert ex["long_short"](Item("long_short", SYM, "1H", 2), NOW) == {"inserted": 7, "error": None}
    assert ex["funding"](Item("funding", SYM, None, 2), NOW) == {"inserted": 7, "error": "timeout"}
