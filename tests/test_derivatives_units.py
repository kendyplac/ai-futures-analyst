"""Stage 7.0: units, conversions and unit mix-ups; ContractInfo contract specs; exact decimals."""

from decimal import Decimal

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, insert, select

from app.database.types import ExactDecimal
from app.derivatives.units import (
    ContractSize,
    PeriodRate,
    Quantity,
    Unit,
    UnitError,
    change,
    coin,
    coin_to_notional,
    contracts,
    contracts_to_size_ccy,
    fraction,
    fraction_to_percent,
    parse_decimal,
    percent,
    percent_to_fraction,
    price,
    ratio,
    ratio_of,
    usd_notional,
)
from app.market_data.models import ContractInfo
from tests.test_okx_adapter import make_okx, real, routes

# ------------------------------------------------------------------ parsing


@pytest.mark.parametrize("good, expected", [
    ("3220104.83000001492", Decimal("3220104.83000001492")), ("0.0000481744138886", Decimal("0.0000481744138886")),
    (7, Decimal(7)), (Decimal("1.5"), Decimal("1.5")), (" 2 ", Decimal(2)), ("-0.00375", Decimal("-0.00375")),
])
def test_parse_decimal_is_exact(good, expected):
    assert parse_decimal(good) == expected


@pytest.mark.parametrize("bad", [0.1, True, "nan", "NaN", "inf", "-Infinity", "", "abc", None, [1]])
def test_parse_decimal_rejects_floats_and_non_finite(bad):
    with pytest.raises(UnitError):
        parse_decimal(bad)


# ------------------------------------------------------------------ mixing rules


def test_same_unit_arithmetic_and_comparison():
    a, b = contracts("10.5"), contracts("2")
    assert (a + b).value == Decimal("12.5") and (a - b).value == Decimal("8.5") and a > b
    assert (coin("1", "btc") + coin("0.5", "BTC")).currency == "BTC"


@pytest.mark.parametrize("left, right", [
    (contracts(1), coin(1, "BTC")),  # contracts vs coin
    (coin(1, "BTC"), coin(1, "ETH")),  # different coins
    (usd_notional(1, "USD"), usd_notional(1, "USDT")),  # USD vs USDT are kept apart
    (percent(1), fraction("0.01")),  # percent vs fraction
    (ratio(2), fraction("0.5")),
    (price(100, "USDT", "BTC"), price(100, "USDT", "ETH")),
    (coin(1, "BTC"), usd_notional(1)),
])
def test_unit_mixups_are_rejected(left, right):
    with pytest.raises(UnitError):
        left + right
    with pytest.raises(UnitError):
        left - right
    with pytest.raises(UnitError):
        left < right
    with pytest.raises(UnitError):
        change(left, right)


def test_no_implicit_multiplication_or_bare_numbers():
    with pytest.raises(UnitError):
        contracts(2) * coin(1, "BTC")
    with pytest.raises(UnitError):
        contracts(2) * 3
    with pytest.raises(UnitError):
        contracts(2) + 3


@pytest.mark.parametrize("make", [
    lambda: Quantity(1, Unit.COIN),  # coin without currency
    lambda: Quantity(1, Unit.CONTRACTS, "BTC"),  # contracts with a currency
    lambda: Quantity(1, Unit.PRICE, "USDT"),  # price without 'per'
    lambda: Quantity(1, Unit.RATIO, per="BTC"),
    lambda: usd_notional(1, "EUR"),
    lambda: price(0, "USDT", "BTC"),
    lambda: ratio(-1),
    lambda: Quantity(0.5, Unit.FRACTION),  # float
])
def test_invalid_quantities(make):
    with pytest.raises(UnitError):
        make()


# ------------------------------------------------------------------ conversions


def test_fraction_percent_round_trip_is_exact():
    f = fraction("0.0000481744138886")
    p = fraction_to_percent(f)
    assert p.unit is Unit.PERCENT and p.value == Decimal("0.00481744138886")
    assert percent_to_fraction(p) == f
    with pytest.raises(UnitError):
        fraction_to_percent(percent(1))


def test_linear_contracts_to_coin_and_notional():
    """Real OKX values (2026-11-28): BTC-USDT-SWAP ctVal 0.01 BTC, OI 3220104.83 contracts."""
    info = ContractInfo("BTC-USDT-SWAP", "BTC", "USDT", "PERPETUAL", "TRADING", contract_value=Decimal("0.01"),
                        contract_value_ccy="BTC", contract_multiplier=Decimal("1"), settle_ccy="USDT",
                        contract_kind="linear")
    size = ContractSize.from_contract_info(info)
    btc = contracts_to_size_ccy(contracts("3220104.83000001492"), size)
    assert btc == coin("32201.0483000001492", "BTC")
    notional = coin_to_notional(btc, price("59387.5", "USDT", "BTC"))
    assert notional.unit is Unit.USD_NOTIONAL and notional.currency == "USDT"
    assert notional.value == Decimal("32201.0483000001492") * Decimal("59387.5")
    with pytest.raises(UnitError):  # price for another coin
        coin_to_notional(btc, price("3000", "USDT", "ETH"))
    with pytest.raises(UnitError):  # quote currency not USD-like
        coin_to_notional(btc, price("1", "ETH", "BTC"))


def test_inverse_contracts_convert_to_usd_not_coin():
    size = ContractSize(Decimal("100"), Decimal("1"), "USD")  # OKX BTC-USD-SWAP: 100 USD per contract
    assert contracts_to_size_ccy(contracts(5), size) == usd_notional(500, "USD")


def test_contract_size_is_never_assumed():
    old_style = ContractInfo("BTCUSDT", "BTC", "USDT", "PERPETUAL", "TRADING")  # e.g. Binance: no spec given
    with pytest.raises(UnitError, match="contract size unknown"):
        ContractSize.from_contract_info(old_style)
    no_mult = ContractInfo("X-USDT-SWAP", "X", "USDT", "PERPETUAL", "TRADING", contract_value=Decimal("1"),
                           contract_value_ccy="X")
    with pytest.raises(UnitError, match="contract_multiplier"):
        ContractSize.from_contract_info(no_mult)
    with pytest.raises(UnitError):
        contracts_to_size_ccy(coin(1, "BTC"), ContractSize(Decimal(1), Decimal(1), "BTC"))


def test_change_absolute_and_percent_are_separate():
    c = change(coin("100", "BTC"), coin("110", "BTC"))
    assert c.absolute == coin("10", "BTC") and c.percent == percent("10")
    down = change(contracts("200"), contracts("150"))
    assert down.absolute == contracts("-50") and down.percent == percent("-25")
    zero_base = change(contracts("0"), contracts("5"))
    assert zero_base.absolute == contracts("5") and zero_base.percent is None  # undefined, never infinity
    neg_base = change(fraction("-0.0002"), fraction("-0.0001"))
    assert neg_base.percent == percent("50")  # relative to |old|


def test_ratio_of_and_zero_denominator():
    assert ratio_of(coin("3", "BTC"), coin("2", "BTC")) == ratio("1.5")
    assert ratio_of(coin("3", "BTC"), coin("0", "BTC")) is None
    with pytest.raises(UnitError):
        ratio_of(coin(1, "BTC"), contracts(1))


def test_period_rate_rescaling_is_labelled_simple_scaling():
    four_h = PeriodRate(fraction("0.0001"), 4 * 3600)
    assert four_h.rescaled(8 * 3600) == PeriodRate(fraction("0.0002"), 8 * 3600)
    assert four_h.rescaled(3600).rate == fraction("0.000025")
    for bad in (lambda: PeriodRate(percent(1), 3600), lambda: PeriodRate(fraction("0.1"), 0),
                lambda: four_h.rescaled(-1)):
        with pytest.raises(UnitError):
            bad()


# ------------------------------------------------------------------ ContractInfo


def test_contract_info_is_backward_compatible():
    old = ContractInfo("BTC-USDT-SWAP", "BTC", "USDT", "PERPETUAL", "TRADING")
    assert old.asset_class == "crypto" and old.contract_value is None and old.contract_kind is None


def test_okx_contract_specs_are_parsed_from_the_real_listing():
    by_id = {c.symbol: c for c in make_okx(routes({"/api/v5/public/instruments": real("instruments_subset")})).list_contracts()}
    btc = by_id["BTC-USDT-SWAP"]
    assert (btc.contract_value, btc.contract_value_ccy, btc.contract_multiplier, btc.settle_ccy, btc.contract_kind) == (
        Decimal("0.01"), "BTC", Decimal("1"), "USDT", "linear")
    inverse = by_id["BTC-USD-SWAP"]
    assert (inverse.contract_value, inverse.contract_value_ccy, inverse.contract_kind) == (Decimal("100"), "USD", "inverse")
    assert by_id["ETH-USDT-SWAP"].contract_value == Decimal("0.1")


def test_okx_missing_or_invalid_contract_specs():
    body = real("instruments_subset")
    row = next(x for x in body["data"] if x["instId"] == "ETH-USDT-SWAP")
    row["ctVal"], row["ctMult"] = "", None
    eth = {c.symbol: c for c in make_okx(routes({"/api/v5/public/instruments": body})).list_contracts()}["ETH-USDT-SWAP"]
    assert eth.contract_value is None and eth.contract_multiplier is None  # missing stays missing
    row["ctVal"] = "0"
    from app.market_data.errors import ExchangeError

    with pytest.raises(ExchangeError, match="non-positive ctVal"):
        make_okx(routes({"/api/v5/public/instruments": body})).list_contracts()


# ------------------------------------------------------------------ exact decimals in the database


def _table_engine(precision=38, scale=18):
    eng = create_engine("sqlite://")
    t = Table("t", MetaData(), Column("id", Integer, primary_key=True), Column("v", ExactDecimal(precision, scale)))
    t.create(eng)
    return eng, t


@pytest.mark.parametrize("value", [
    "3220104.83000001492", "1912355856.4404088606896", "0.0000481744138886", "-0.00375", "0", "100", "1E+5",
    "0.000000000000000001",
])
def test_exact_decimal_round_trip_on_sqlite(value):
    eng, t = _table_engine()
    with eng.begin() as c:
        c.execute(insert(t).values(v=Decimal(value)))
        got = c.execute(select(t.c.v)).scalar()
    assert isinstance(got, Decimal) and got == Decimal(value)  # no float rounding


@pytest.mark.parametrize("bad, err", [
    (0.1, TypeError), (True, TypeError), (Decimal("NaN"), ValueError), (Decimal("Infinity"), ValueError),
    (Decimal("0.0000000000000000001"), ValueError),  # 19 decimals: would be rounded by NUMERIC(38, 18)
    (Decimal("1" * 21), ValueError),  # 21 integer digits: does not fit
])
def test_exact_decimal_never_rounds_silently(bad, err):
    from sqlalchemy.exc import StatementError

    eng, t = _table_engine()
    with pytest.raises(StatementError) as exc:
        with eng.begin() as c:
            c.execute(insert(t).values(v=bad))
    assert isinstance(exc.value.orig, err)  # refused before reaching the database
    with eng.connect() as c:
        assert c.execute(select(t.c.v)).all() == []  # nothing (rounded) was stored
