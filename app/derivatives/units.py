"""Explicit units for derivatives data. Nothing is ever converted or combined implicitly.

Every number is a :class:`Quantity` with a :class:`Unit` and, where it matters, a currency:

* ``CONTRACTS``     number of contracts (exchange-specific size; see ContractInfo)
* ``COIN``          an amount of a coin, ``currency`` = the coin (e.g. 32201.05 BTC)
* ``USD_NOTIONAL``  a value in a USD-like currency, ``currency`` = "USD" / "USDT" / ... (kept apart)
* ``PRICE``         ``currency`` per one ``per`` (e.g. 59387 USDT per BTC)
* ``FRACTION``      a decimal fraction, e.g. a funding rate 0.0001 (= 0.01 %)
* ``PERCENT``       a percentage, e.g. 0.01 (= 0.0001 as a fraction)
* ``RATIO``         a dimensionless ratio, e.g. long/short accounts 2.71

Rules enforced here (UnitError otherwise):

* add / subtract / compare only identical units with identical currencies;
* no multiplication of quantities: conversions are explicit functions that state their inputs;
* values are Decimal; floats, NaN and infinities are rejected (``parse_decimal``);
* nothing is assumed: a missing contract size or a price in another currency is an error,
  never a default of 1;
* EXACT operations (add, subtract, contract and notional conversions, fraction <-> percent) run in
  a local Decimal context with ample precision and the Inexact trap: they either give the exact
  result or raise UnitError - the global 28-digit context can never round them silently;
* DIVISION-based results (percent change, ratio_of, PeriodRate.rescaled) can be non-terminating
  (1/3); they are computed with 50 significant digits and documented as rounded, not exact.
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow, localcontext
from enum import StrEnum
from typing import Any


class UnitError(ValueError):
    """Invalid number, unit mix-up or conversion without the required information."""


class Unit(StrEnum):
    CONTRACTS = "contracts"
    COIN = "coin"
    USD_NOTIONAL = "usd_notional"
    PRICE = "price"
    FRACTION = "fraction"
    PERCENT = "percent"
    RATIO = "ratio"


_NEEDS_CURRENCY = {Unit.COIN, Unit.USD_NOTIONAL, Unit.PRICE}
USD_LIKE = frozenset({"USD", "USDT", "USDC"})  # quoted currencies a USD notional may be expressed in


_EXACT = Context(prec=1000, traps=[Inexact, InvalidOperation, Overflow, DivisionByZero])
_ROUNDED = Context(prec=50, traps=[InvalidOperation, Overflow, DivisionByZero])
ROUNDED_DIGITS = 50  # significant digits of division-based (non-exact) results


def exact(compute: Callable[[], Decimal], what: str = "result") -> Decimal:
    """Evaluate ``compute`` with exact Decimal arithmetic; UnitError instead of any rounding."""
    try:
        with localcontext(_EXACT):
            return +compute()
    except Inexact:
        raise UnitError(f"{what} cannot be represented exactly") from None
    except (InvalidOperation, Overflow, DivisionByZero) as exc:
        raise UnitError(f"{what}: {type(exc).__name__}") from None


def exact_mul(*values: Decimal) -> Decimal:
    def run() -> Decimal:
        out = Decimal(1)
        for v in values:
            out *= v
        return out

    return exact(run, "product")


def rounded(compute: Callable[[], Decimal]) -> Decimal:
    """Evaluate a division-based value with ROUNDED_DIGITS significant digits (documented rounding)."""
    with localcontext(_ROUNDED):
        return +compute()


def parse_decimal(value: Any, what: str = "value") -> Decimal:
    """Exact Decimal from a Decimal, an int or a numeric string. Floats are rejected: they are
    already rounded (0.1 is not 0.1), which would silently corrupt exchange numbers."""
    if isinstance(value, bool) or isinstance(value, float):
        raise UnitError(f"{what}: {type(value).__name__} is not accepted; pass a string or Decimal")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, (int, str)):
        try:
            number = Decimal(str(value).strip())
        except InvalidOperation:
            raise UnitError(f"{what}: not a number: {str(value)[:40]!r}") from None
    else:
        raise UnitError(f"{what}: unsupported type {type(value).__name__}")
    if not number.is_finite():
        raise UnitError(f"{what}: non-finite value {number}")
    return number


@dataclass(frozen=True, slots=True)
class Quantity:
    value: Decimal
    unit: Unit
    currency: str | None = None  # COIN: the coin; USD_NOTIONAL: USD/USDT/...; PRICE: quote currency
    per: str | None = None  # PRICE only: the priced asset (USDT per BTC)

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", parse_decimal(self.value, f"{self.unit} quantity"))
        if not isinstance(self.unit, Unit):
            raise UnitError(f"unknown unit {self.unit!r}")
        if self.unit in _NEEDS_CURRENCY and not self.currency:
            raise UnitError(f"{self.unit} needs a currency")
        if self.unit not in _NEEDS_CURRENCY and self.currency is not None:
            raise UnitError(f"{self.unit} has no currency")
        if (self.unit is Unit.PRICE) != (self.per is not None):
            raise UnitError("'per' is required for PRICE and only for PRICE")
        if self.currency is not None:
            object.__setattr__(self, "currency", self.currency.upper())
        if self.per is not None:
            object.__setattr__(self, "per", self.per.upper())

    @property
    def dimension(self) -> tuple[Unit, str | None, str | None]:
        return self.unit, self.currency, self.per

    def _same(self, other: Any, op: str) -> "Quantity":
        if not isinstance(other, Quantity):
            raise UnitError(f"cannot {op} {self.describe()} and a bare {type(other).__name__}")
        if self.dimension != other.dimension:
            raise UnitError(f"cannot {op} {self.describe()} and {other.describe()}")
        return other

    def __add__(self, other: Any) -> "Quantity":
        o = self._same(other, "add")
        return Quantity(exact(lambda: self.value + o.value, "sum"), self.unit, self.currency, self.per)

    def __sub__(self, other: Any) -> "Quantity":
        o = self._same(other, "subtract")
        return Quantity(exact(lambda: self.value - o.value, "difference"), self.unit, self.currency, self.per)

    def __mul__(self, other: Any):
        raise UnitError("quantities are never multiplied implicitly; use an explicit conversion")

    __rmul__ = __truediv__ = __rtruediv__ = __mul__

    def __lt__(self, other: Any) -> bool:
        return self.value < self._same(other, "compare").value

    def __le__(self, other: Any) -> bool:
        return self.value <= self._same(other, "compare").value

    def __gt__(self, other: Any) -> bool:
        return self.value > self._same(other, "compare").value

    def __ge__(self, other: Any) -> bool:
        return self.value >= self._same(other, "compare").value

    def describe(self) -> str:
        if self.unit is Unit.PRICE:
            return f"{self.value} {self.currency}/{self.per}"
        return f"{self.value} {self.currency or self.unit.value}" + (f" ({self.unit.value})" if self.currency else "")


# ------------------------------------------------------------------ constructors


def contracts(value: Any) -> Quantity:
    return Quantity(value, Unit.CONTRACTS)


def coin(value: Any, ccy: str) -> Quantity:
    return Quantity(value, Unit.COIN, ccy)


def usd_notional(value: Any, ccy: str = "USD") -> Quantity:
    if ccy.upper() not in USD_LIKE:
        raise UnitError(f"{ccy} is not a USD-like currency {sorted(USD_LIKE)}")
    return Quantity(value, Unit.USD_NOTIONAL, ccy)


def price(value: Any, quote_ccy: str, base_ccy: str) -> Quantity:
    q = Quantity(value, Unit.PRICE, quote_ccy, base_ccy)
    if q.value <= 0:
        raise UnitError("a price must be > 0")
    return q


def fraction(value: Any) -> Quantity:
    return Quantity(value, Unit.FRACTION)


def percent(value: Any) -> Quantity:
    return Quantity(value, Unit.PERCENT)


def ratio(value: Any) -> Quantity:
    q = Quantity(value, Unit.RATIO)
    if q.value < 0:
        raise UnitError("a ratio cannot be negative")
    return q


# ------------------------------------------------------------------ conversions


def fraction_to_percent(q: Quantity) -> Quantity:
    _expect(q, Unit.FRACTION)
    return percent(exact_mul(q.value, Decimal(100)))


def percent_to_fraction(q: Quantity) -> Quantity:
    _expect(q, Unit.PERCENT)
    return fraction(exact(lambda: q.value / 100, "percent / 100"))  # always terminates


@dataclass(frozen=True, slots=True)
class ContractSize:
    """Size of one contract: ``value x multiplier`` in ``currency`` (from ContractInfo)."""

    value: Decimal
    multiplier: Decimal
    currency: str

    @classmethod
    def from_contract_info(cls, info: Any) -> "ContractSize":
        """Requires ctVal, ctMult and ctValCcy; a missing field is an error, never assumed."""
        missing = [n for n in ("contract_value", "contract_multiplier", "contract_value_ccy")
                   if getattr(info, n, None) in (None, "")]
        if missing:
            raise UnitError(f"{getattr(info, 'symbol', '?')}: contract size unknown (missing {missing})")
        size = cls(parse_decimal(info.contract_value, "contract_value"),
                   parse_decimal(info.contract_multiplier, "contract_multiplier"),
                   str(info.contract_value_ccy).upper())
        if size.value <= 0 or size.multiplier <= 0:
            raise UnitError("contract value and multiplier must be > 0")
        return size


def contracts_to_size_ccy(q: Quantity, size: ContractSize) -> Quantity:
    """Contracts -> the contract-value currency: a COIN amount for linear contracts (ctValCcy =
    the base coin) or a USD notional for inverse contracts (ctValCcy = USD)."""
    _expect(q, Unit.CONTRACTS)
    amount = exact_mul(q.value, size.value, size.multiplier)
    if size.currency in USD_LIKE:
        return usd_notional(amount, size.currency)
    return coin(amount, size.currency)


def coin_to_notional(amount: Quantity, px: Quantity) -> Quantity:
    """COIN x PRICE (quote per that coin) -> USD notional in the price's quote currency.
    The price must be for exactly that coin and quoted in a USD-like currency."""
    _expect(amount, Unit.COIN)
    _expect(px, Unit.PRICE)
    if px.per != amount.currency:
        raise UnitError(f"price is per {px.per}, amount is in {amount.currency}")
    return usd_notional(exact_mul(amount.value, px.value), px.currency)  # rejects non-USD quote currencies


def ratio_of(numerator: Quantity, denominator: Quantity) -> Quantity | None:
    """numerator / denominator of the SAME dimension -> RATIO (ROUNDED_DIGITS significant digits);
    None when the denominator is 0 (undefined, never infinity or zero)."""
    if numerator.dimension != denominator.dimension:
        raise UnitError(f"ratio of {numerator.describe()} and {denominator.describe()}")
    if denominator.value == 0:
        return None
    return Quantity(rounded(lambda: numerator.value / denominator.value), Unit.RATIO)  # may be negative


@dataclass(frozen=True, slots=True)
class Change:
    """Change between two values of the same dimension: absolute (same unit, exact) and relative
    (ROUNDED_DIGITS significant digits). ``percent`` is None when the old value is 0 (undefined)."""

    absolute: Quantity
    percent: Quantity | None


def change(old: Quantity, new: Quantity) -> Change:
    delta = new - old  # raises on a unit / currency mix-up
    pct = None if old.value == 0 else percent(rounded(lambda: delta.value * 100 / abs(old.value)))
    return Change(delta, pct)


@dataclass(frozen=True, slots=True)
class PeriodRate:
    """A rate (FRACTION) that applies once per ``period_seconds`` (e.g. funding every 4 h)."""

    rate: Quantity
    period_seconds: int

    def __post_init__(self) -> None:
        _expect(self.rate, Unit.FRACTION)
        if not isinstance(self.period_seconds, int) or self.period_seconds <= 0:
            raise UnitError("period_seconds must be a positive integer")

    def rescaled(self, target_seconds: int) -> "PeriodRate":
        """Simple (non-compounded) rescaling, e.g. a 4 h rate x 2 = 8 h equivalent. Labelled as
        an equivalent: it is NOT what was actually charged per target period. Division-based:
        ROUNDED_DIGITS significant digits."""
        if not isinstance(target_seconds, int) or target_seconds <= 0:
            raise UnitError("target_seconds must be a positive integer")
        value = rounded(lambda: self.rate.value * target_seconds / self.period_seconds)
        return PeriodRate(fraction(value), target_seconds)


def _expect(q: Quantity, unit: Unit) -> None:
    if not isinstance(q, Quantity) or q.unit is not unit:
        got = q.describe() if isinstance(q, Quantity) else type(q).__name__
        raise UnitError(f"expected {unit.value}, got {got}")
