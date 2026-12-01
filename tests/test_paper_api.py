"""Stage 14: the forward-test API is read-only and returns exactly the CLI's JSON; the CLI's write commands (freeze,
start, tick, loop, stop) and their exit codes; the bounded loop; migration 0013; a safety scan (no order execution,
no trading credentials anywhere in the paper-trading package)."""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.database import get_engine
from app.main import app
from app.paper_trading import __main__ as cli
from app.paper_trading import engine as pe
from tests.test_paper_trading import (  # noqa: F401
    BTC,
    FLAT,
    T0,
    H,
    M,
    Script,
    ev,
    put,
    settings,
    version,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(engine, monkeypatch, version):  # noqa: F811 - the shared fixture
    s = settings(derivatives_enabled=True)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    app.dependency_overrides[get_engine] = lambda: engine
    name = version("t-api")
    pe.freeze(engine, s, name, now=T0)
    run = pe.start_run(engine, name, now=T0)["run_id"]
    put(engine, [FLAT, (100, 104, 99, 103), (103, 106, 102, 105), (105, 116, 104, 115), FLAT])
    pe.advance_run(engine, s, run, now=T0 + 5 * H + M, evaluator=Script({(BTC, T0 + H): ev("LONG")}))
    c = TestClient(app)
    c.engine, c.run, c.settings = engine, run, s
    yield c
    app.dependency_overrides.clear()


def run_cli(c, argv, capsys, **kw):
    code = cli.main(argv, engine=c.engine, clock=kw.pop("clock", lambda: T0 + 6 * H), **kw)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_every_paper_route_is_read_only():
    paths = app.openapi()["paths"]
    paper = {p: set(ops) for p, ops in paths.items() if p.startswith("/paper")}
    assert len(paper) == 15 and all(ops == {"get"} for ops in paper.values())


@pytest.mark.parametrize("path,argv", [
    ("/paper/runs", ["runs"]), ("/paper/runs/{run}", ["run", "{run}"]),
    ("/paper/runs/{run}/positions?status=all", ["positions", "{run}", "--status", "all"]),
    ("/paper/runs/{run}/trades", ["trades", "{run}"]),
    ("/paper/runs/{run}/decisions?outcome=NO_TRADE&limit=3", ["decisions", "{run}", "--outcome", "NO_TRADE",
                                                             "--limit", "3"]),
    ("/paper/runs/{run}/no-trade", ["no-trade", "{run}"]), ("/paper/runs/{run}/metrics", ["metrics", "{run}"]),
    ("/paper/runs/{run}/breakdown", ["breakdown", "{run}"]), ("/paper/runs/{run}/equity", ["equity", "{run}"]),
    ("/paper/strategies", ["strategies"]), ("/paper/strategies/t-api", ["strategy", "t-api"]),
    ("/paper/ticks", ["ticks"]),
])
def test_api_and_cli_return_the_same_json(client, capsys, path, argv):
    r = client.get(path.replace("{run}", str(client.run)))
    assert r.status_code == 200
    code, out, _ = run_cli(client, [a.replace("{run}", str(client.run)) for a in argv], capsys)
    assert code == 0 and json.loads(out) == r.json()
    assert "SIMULATED" in r.json()["mode"]


def test_views_report_the_simulated_trade(client):
    trades = client.get(f"/paper/runs/{client.run}/trades").json()["trades"]
    assert len(trades) == 1 and trades[0]["exit_reason"] == "take_profit" and trades[0]["side"] == "LONG"
    ev_ = client.get(f"/paper/runs/{client.run}/evaluation").json()
    assert ev_["verdict"] == "INSUFFICIENT DATA — CONTINUE FORWARD TESTING" and ev_["promotion"] == "never automatic"
    st = client.get("/paper/status").json()
    assert st["active_runs"][0]["id"] == client.run and "no real money" in st["safety"]
    assert client.get("/paper/health").json()["warnings"]  # no tick has run: reported, not hidden


def test_errors(client):
    assert client.get("/paper/runs/999").status_code == 404
    assert client.get("/paper/strategies/nope").status_code == 404
    r = client.get(f"/paper/runs/{client.run}/positions?status=bogus")
    assert r.status_code == 422 and r.json()["error"]["category"] == "invalid_parameter"
    assert client.get(f"/paper/runs/{client.run}/decisions?outcome=MAYBE").status_code == 422
    assert client.post("/paper/runs").status_code == 405


def test_cli_write_commands_and_exit_codes(client, capsys):
    assert run_cli(client, ["start", "t-api"], capsys)[0] == 3  # already active
    assert run_cli(client, ["freeze", "candidate-wider-stop-1"], capsys)[0] == 0
    code, _, err = run_cli(client, ["start", "candidate-wider-stop-1"], capsys)
    assert code == 3 and "experimental" in err
    assert run_cli(client, ["run", "999"], capsys)[0] == 2
    code, out, _ = run_cli(client, ["tick", "--no-collect"], capsys, evaluator=Script())
    assert code == 0 and json.loads(out)["status"] == "completed"
    code, out, _ = run_cli(client, ["stop", str(client.run), "--reason", "end of test period"], capsys)
    assert code == 0 and json.loads(out)["status"] == "stopped"
    assert run_cli(client, ["stop", str(client.run), "--reason", "again"], capsys)[0] == 3


def ticking(start):
    state = {"t": start}

    def clock():
        state["t"] += timedelta(seconds=1)
        return state["t"]

    return clock


def test_the_loop_is_bounded_and_stops_loudly(client, capsys):
    sleeps = []
    clock = ticking(T0 + 6 * H)
    code, out, _ = run_cli(client, ["loop", "--interval", "300", "--max-ticks", "3", "--no-collect"], capsys,
                           clock=clock, evaluator=Script(), sleep=sleeps.append)
    lines = [json.loads(x) for x in out.splitlines()]
    assert code == 0 and [x["tick"] for x in lines] == [1, 2, 3] and len(sleeps) == 2
    assert run_cli(client, ["loop", "--interval", "5", "--max-ticks", "3"], capsys)[0] == 2  # interval too short

    def broken(*a, **k):
        raise RuntimeError("evaluator down")

    code, out, err = run_cli(client, ["loop", "--interval", "60", "--max-ticks", "10", "--max-failures", "2",
                                      "--no-collect"], capsys, clock=clock, evaluator=broken,
                             sleep=lambda s: None)
    # a failing evaluation is recorded as NO TRADE evaluation_error (the run continues), so ticks still complete
    assert code == 0
    pe.stop_run(client.engine, client.run, now=T0 + 9 * H, reason="t")
    pe.freeze(client.engine, client.settings, "forward-candidate-1", now=T0)
    pe.start_run(client.engine, "forward-candidate-1", now=T0)
    from sqlalchemy import update
    from sqlalchemy.orm import Session

    from app.database.models import StrategyVersion

    with Session(client.engine) as s, s.begin():  # every remaining run fails its integrity check -> failed ticks
        s.execute(update(StrategyVersion).values(config_hash="0" * 64))
    code, out, err = run_cli(client, ["loop", "--interval", "60", "--max-ticks", "10", "--max-failures", "2",
                                      "--no-collect"], capsys, clock=clock, evaluator=Script(),
                             sleep=lambda s: None)
    # tick 1 fails (the run is invalidated, not silently skipped); tick 2 has nothing left to observe: stop, exit 3
    lines = [json.loads(x) for x in out.splitlines()]
    assert code == 3 and "no active forward run" in err and [x["status"] for x in lines] == ["failed", "completed"]
    assert pe.tick(client.engine, client.settings, clock=clock, collect=False)["active_runs"] == 0


def test_migration_0013_upgrade_and_downgrade(tmp_path):
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from alembic import command

    url = f"sqlite:///{tmp_path / 'm.db'}"
    c = Config(str(ROOT / "alembic.ini"))
    c.set_main_option("script_location", str(ROOT / "alembic"))
    c.attributes["sqlalchemy_url"] = url
    command.upgrade(c, "0012")
    before = set(inspect(create_engine(url)).get_table_names())
    command.upgrade(c, "0013")
    assert set(inspect(create_engine(url)).get_table_names()) - before == {
        "strategy_versions", "forward_runs", "forward_decisions", "paper_positions", "paper_position_events",
        "paper_equity", "paper_ticks"}
    command.downgrade(c, "0012")
    assert set(inspect(create_engine(url)).get_table_names()) == before


def test_safety_no_order_execution_or_trading_credentials():
    forbidden = ("/api/v5/trade", "/api/v5/account", "/api/v5/asset", "place_order", "create_order",
                 "cancel_order", "api_secret", "secret_key", "passphrase", "ok-access-sign", "withdraw(",
                 "set_leverage", "private_key")
    for path in (ROOT / "app" / "paper_trading").glob("*.py"):
        text = path.read_text().lower()
        for word in forbidden:
            assert word.lower() not in text, f"{path.name} contains {word!r}"
