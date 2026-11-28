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


class ExactDecimal(TypeDecorator):
    """Exact decimals on every backend (Stage 7 derivatives tables).

    PostgreSQL: ``NUMERIC(precision, scale)``. SQLite (tests only) has no exact decimal type and
    would silently round to a 64-bit float (~15 significant digits), so values are stored there as
    canonical decimal strings instead. Floats, NaN and infinities are rejected on write: a value
    must arrive as ``Decimal``, ``int`` or a numeric string.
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
        if isinstance(value, (bool, float)):
            raise TypeError("ExactDecimal accepts Decimal, int or numeric strings, not float/bool")
        number = Decimal(str(value)) if not isinstance(value, Decimal) else value
        if not number.is_finite():
            raise ValueError("non-finite decimal is not allowed")
        canonical = number.normalize() if number != 0 else Decimal(0)
        exponent = canonical.as_tuple().exponent
        decimals = max(0, -exponent)
        int_digits = len(canonical.as_tuple().digits) + exponent  # digits before the decimal point
        if decimals > self.scale or max(int_digits, 0) > self.precision - self.scale:
            # Never round silently: the database would otherwise store a different number.
            raise ValueError(f"{number} does not fit NUMERIC({self.precision}, {self.scale})")
        if dialect.name == "sqlite":
            return format(canonical, "f")  # canonical: 0.010 and 0.01 are the same key
        return number

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value if isinstance(value, Decimal) else Decimal(str(value))
