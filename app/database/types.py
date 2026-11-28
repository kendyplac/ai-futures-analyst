"""Custom column types."""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import DateTime, Numeric, String
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator):
    """Timezone-aware UTC datetimes on every backend.

    Rejects naive datetimes on write; always returns aware UTC on read (SQLite
    would otherwise hand back naive values).
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime is not allowed; use timezone-aware UTC")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def canonical_decimal(number: Decimal) -> Decimal:
    """The same number without trailing zeros (1.2300 -> 1.23, 100 -> 1E+2, -0.0 -> 0), computed from the
    digit tuple only - no Decimal context, so the value can never change."""
    sign, digits, exponent = number.as_tuple()
    digits = list(digits)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    if digits == [0]:
        return Decimal(0)  # 0, -0, 0.000 are all the same number
    return Decimal((sign, tuple(digits), exponent))


def fit_decimal(value, precision: int, scale: int) -> Decimal:
    """Check that ``value`` fits NUMERIC(precision, scale) WITHOUT rounding and return its canonical
    form (trailing zeros removed; numerically identical). Uses only the digit tuple of the Decimal -
    no Decimal context, so nothing can be rounded on the way. ValueError / TypeError otherwise."""
    if isinstance(value, (bool, float)):
        raise TypeError("exact decimals accept Decimal, int or numeric strings, not float/bool")
    number = value if isinstance(value, Decimal) else Decimal(str(value))  # exact for int / str
    if not number.is_finite():
        raise ValueError("non-finite decimal is not allowed")
    canonical = canonical_decimal(number)
    if canonical == 0:
        return canonical
    _, digits, exponent = canonical.as_tuple()
    decimals = max(0, -exponent)
    int_digits = max(0, len(digits) + exponent)  # digits before the decimal point
    if decimals > scale or int_digits > precision - scale:
        raise ValueError(f"{number} does not fit NUMERIC({precision}, {scale}) without rounding")
    return canonical


class ExactDecimal(TypeDecorator):
    """Exact decimals on every backend (Stage 7 derivatives tables).

    PostgreSQL: ``NUMERIC(precision, scale)`` - the production database. SQLite (tests only) has no
    exact decimal type and would round to a 64-bit float, so values are stored there as canonical
    decimal strings. Floats, NaN and infinities are rejected; a value that does not fit
    NUMERIC(precision, scale) exactly is rejected, never rounded (see fit_decimal).

    SQLite caveat: because the stored value is TEXT, SQL ``ORDER BY`` / ``<`` / ``>`` on these
    columns compare strings, not numbers, on SQLite. Only equality (unique keys, canonical strings)
    and the sign CHECK constraints (text comparison against 0) are reliable there. Never sort or
    range-filter ExactDecimal columns in SQL; the derivatives repository orders by time and id only.
    """

    impl = Numeric
    cache_ok = True

    def __init__(self, precision: int = 38, scale: int = 18) -> None:
        super().__init__()
        self.precision, self.scale = precision, scale

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(self.precision + 3))
        return dialect.type_descriptor(Numeric(self.precision, self.scale, asdecimal=True))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        canonical = fit_decimal(value, self.precision, self.scale)
        if dialect.name == "sqlite":
            return format(canonical, "f")  # no precision given -> no rounding; 0.010 and 0.01 -> "0.01"
        return canonical  # fits the scale exactly, so PostgreSQL stores it without rounding

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        number = value if isinstance(value, Decimal) else Decimal(str(value))
        # PostgreSQL pads to the column scale (0.000048174413888600); return the same canonical value
        # on every backend so reads and outputs do not depend on the database.
        return canonical_decimal(number)
