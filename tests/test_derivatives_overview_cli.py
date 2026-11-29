"""Stage 7.5 close-out: ``python -m app.derivatives overview`` (database only). SYNTHETIC records and candles saved
through the real repositories; no network."""

import json
import re
import socket
from datetime import timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.derivatives.__main__ as cli
import app.derivatives.api as api_mod
from app.config import Settings
from app.database import get_engine
from app.derivatives.models import LiquidatedSide
from app.derivatives.repository import DerivativesRepository
from app.main import app
from app.market_data.repository import CandleRepository
from tests.test_derivatives_horizon_api import (
    SYM,
    H,
    M,
    T,
    liquidation,
    ls_bar,
    oi_bar,
    settled,
)
from tests.test_derivatives_overview_api import seed_everything
from tests.test_derivatives_price_oi_api import candle

OTHER = "ETH-USDT-SWAP"
# every subcommand before Stage 7.5 - the close-out only adds "overview"
EXISTING_COMMANDS = {
    "funding-current", "funding-history", "funding-latest", "funding-status",
    "oi-current", "oi-backfill", "oi-latest", "oi-history", "oi-analytics", "oi-status",
    "ls-current", "ls-backfill", "ls-latest", "ls-history", "ls-analytics", "ls-status",
    "liquidations-start", "liquidations-latest", "liquidations-history", "liquidations-analytics",
    "liquidations-status",
}


@pytest.fixture
def client(engine, monkeypatch):
    settings = Settings(_env_file=None)
    monkeypatch.setattr(api_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.engine, c.repo, c.candles = engine, DerivativesRepository(engine), CandleRepository(engine)
    yield c
    app.dependency_overrides.clear()


def run(client, capsys, *args):
    code = cli.main(["overview", *args], engine=client.engine)
    out, err = capsys.readouterr()
    return code, out, err


def api(client, symbol=SYM, **params):
    r = client.get(f"/derivatives/overview/okx/{symbol}", params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ equivalence with the API


def test_cli_output_equals_the_api_response(client, capsys):
    seed_everything(client)
    code, out, err = run(client, capsys, "--symbols", SYM, "--as-of", T.isoformat())
    assert code == 0 and err == ""
    assert json.loads(out) == [api(client, as_of=T.isoformat())]


def test_non_default_parameters_equal_the_api_response(client, capsys):
    seed_everything(client)
    code, out, _ = run(client, capsys, "--symbols", SYM, "--as-of", T.isoformat(), "--timeframe", "4H", "--unit", "usd",
                       "--long-short-dataset", "top_positions", "--funding-kind", "estimate")
    assert code == 0
    assert json.loads(out) == [api(client, as_of=T.isoformat(), timeframe="4H", unit="usd",
                                   long_short_dataset="top_positions", funding_kind="estimate")]


def test_several_symbols_share_one_as_of_and_each_equals_its_api_response(client, capsys):
    seed_everything(client)  # BTC only: ETH has no data at all
    code, out, _ = run(client, capsys, "--symbols", f"{SYM}, {OTHER.lower()}", "--as-of", T.isoformat())
    btc, eth = json.loads(out)
    assert code == 0 and (btc["symbol"], eth["symbol"]) == (SYM, OTHER)  # input order kept, symbols upper-cased
    assert btc == api(client, as_of=T.isoformat()) and eth == api(client, OTHER, as_of=T.isoformat())
    assert btc["data_quality"]["components_available"] == eth["data_quality"]["components_available"] == 5
    assert set(eth["components"]["open_interest"]["horizon_statuses"].values()) == {"NO_DATA"}
    code, out, _ = run(client, capsys, "--symbols", f"{SYM},{OTHER}")  # --as-of omitted: resolved ONCE
    stamps = {o["as_of"] for o in json.loads(out)}
    assert code == 0 and len(stamps) == 1
    assert {c["analytics"]["as_of"] for o in json.loads(out) for c in o["components"].values()} == stamps


# ------------------------------------------------------------------ as_of


def test_as_of_is_normalised_deterministic_and_never_sees_later_rows(client, capsys):
    seed_everything(client)
    first = run(client, capsys, "--symbols", SYM, "--as-of", T.isoformat())[1]
    assert run(client, capsys, "--symbols", SYM, "--as-of", T.isoformat())[1] == first  # identical output
    shifted = T.astimezone(timezone(timedelta(hours=8))).isoformat()  # the same instant at UTC+8
    assert run(client, capsys, "--symbols", SYM, "--as-of", shifted)[1] == first
    assert run(client, capsys, "--symbols", SYM, "--as-of", T.isoformat().replace("+00:00", "Z"))[1] == first
    for record in (oi_bar(T + H, "9999"), ls_bar(T + H, "9"), settled(T + 6 * H, "0.009"),
                   liquidation(T - 5 * M, LiquidatedSide.LONG, "7", "60000", received=T + M)):
        client.repo.save([record])  # each known only after as_of
    client.candles.save_candles([candle(T + H, "99999")])
    assert run(client, capsys, "--symbols", SYM, "--as-of", T.isoformat())[1] == first


@pytest.mark.parametrize("value", ["2026-11-28T10:00:00", "yesterday", ""])
def test_naive_or_unparsable_as_of_is_rejected(client, capsys, value):
    with pytest.raises(SystemExit) as exc:
        cli.main(["overview", "--symbols", SYM, "--as-of", value], engine=client.engine)
    assert exc.value.code == 2 and "--as-of" in capsys.readouterr().err


def test_future_as_of_is_rejected(client, capsys):
    code, out, err = run(client, capsys, "--symbols", SYM, "--as-of", "2999-01-01T00:00:00Z")
    assert code == 2 and out == "" and "cannot be in the future" in err


# ------------------------------------------------------------------ arguments, database, network


@pytest.mark.parametrize("symbols,needle", [("BTC", "USDT perpetuals"), ("BTC-USDT-SWAP,BTC-USD-SWAP", "BTC-USD-SWAP"),
                                            (" , ", "USDT perpetuals")])
def test_invalid_symbols_are_rejected(client, capsys, symbols, needle):
    code, out, err = run(client, capsys, "--symbols", symbols)
    assert code == 2 and out == "" and needle in err


@pytest.mark.parametrize("timeframe", ["1h", "snapshot", "bogus"])
def test_invalid_timeframes_are_rejected(client, capsys, timeframe):
    code, out, err = run(client, capsys, "--symbols", SYM, "--timeframe", timeframe)
    assert code == 2 and out == "" and "OKX bar size" in err


@pytest.mark.parametrize("args", [[], ["--symbols", SYM, "--unit", "lots"],
                                  ["--symbols", SYM, "--long-short-dataset", "currency_accounts"],
                                  ["--symbols", SYM, "--funding-kind", "predicted"]])
def test_invalid_arguments_are_rejected_by_the_parser(client, capsys, args):
    with pytest.raises(SystemExit) as exc:
        cli.main(["overview", *args], engine=client.engine)
    assert exc.value.code == 2 and capsys.readouterr().out == ""


def test_unaligned_timeframe_is_a_status_not_an_error(client, capsys):
    code, out, _ = run(client, capsys, "--symbols", SYM, "--as-of", T.isoformat(), "--timeframe", "1D")
    [view] = json.loads(out)
    assert code == 0 and view == api(client, as_of=T.isoformat(), timeframe="1D")
    assert view["price_alignment"]["state"] == "UNALIGNED"


def test_missing_database_configuration_is_a_clear_error(monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr("app.database.get_engine", lambda: None)
    assert cli.main(["overview", "--symbols", SYM]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "AFA_DATABASE_URL is not set" in err


def test_overview_makes_no_network_calls(client, capsys, monkeypatch):
    if client.engine.dialect.name != "sqlite":
        pytest.skip("a database server is itself reached over the network; in-memory SQLite proves the point")
    seed_everything(client)

    def refuse(*args, **kwargs):
        raise AssertionError("the overview must not open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    adapters = []
    code = cli.main(["overview", "--symbols", f"{SYM},{OTHER}", "--as-of", T.isoformat()], engine=client.engine,
                    adapter_factory=lambda s: adapters.append(s), ws_connect=refuse)
    assert code == 0 and adapters == [] and len(json.loads(capsys.readouterr().out)) == 2  # no exchange adapter built


# ------------------------------------------------------------------ the existing commands are unchanged


def test_overview_is_the_only_new_subcommand(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    found = next(set(m.split(",")) for m in re.findall(r"\{([a-z,-]+)\}", capsys.readouterr().out)
                 if "funding-current" in m)
    assert found == EXISTING_COMMANDS | {"overview"}
