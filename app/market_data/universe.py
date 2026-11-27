"""Symbol universe selection against the exchange's real contract listing."""

from dataclasses import dataclass, field

from app.config.settings import MAX_SYMBOLS
from app.market_data.models import ContractInfo

REQUIRED_CONTRACT_TYPE = "PERPETUAL"
REQUIRED_QUOTE = "USDT"
REQUIRED_STATUS = "TRADING"
REQUIRED_ASSET_CLASS = "crypto"


@dataclass(frozen=True, slots=True)
class UniverseResult:
    selected: list[str] = field(default_factory=list)
    # symbol -> machine-readable reason
    unavailable: dict[str, str] = field(default_factory=dict)


def contract_rejection_reason(contract: ContractInfo) -> str | None:
    """None when the contract is an active USDT perpetual."""
    if contract.contract_type != REQUIRED_CONTRACT_TYPE:
        return f"not_perpetual(contract_type={contract.contract_type or 'unknown'})"
    if contract.quote_asset != REQUIRED_QUOTE:
        return f"not_usdt_quoted(quote_asset={contract.quote_asset or 'unknown'})"
    if contract.asset_class != REQUIRED_ASSET_CLASS:
        return f"not_crypto(asset_class={contract.asset_class})"
    if contract.status != REQUIRED_STATUS:
        return f"not_trading(status={contract.status or 'unknown'})"
    return None


def select_universe(
    contracts: list[ContractInfo], requested: list[str], *, max_symbols: int = MAX_SYMBOLS
) -> UniverseResult:
    """Pick the requested symbols that are active USDT perpetuals on the exchange.

    Never assumes a symbol exists: anything missing or unsupported is reported in
    ``unavailable`` with the reason. Order of ``requested`` is preserved.
    """
    by_symbol = {c.symbol: c for c in contracts}
    selected: list[str] = []
    unavailable: dict[str, str] = {}
    for symbol in dict.fromkeys(s.upper() for s in requested):
        contract = by_symbol.get(symbol)
        if contract is None:
            unavailable[symbol] = "not_listed"
            continue
        reason = contract_rejection_reason(contract)
        if reason is not None:
            unavailable[symbol] = reason
        elif len(selected) >= max_symbols:
            unavailable[symbol] = "over_max_symbols"
        else:
            selected.append(symbol)
    return UniverseResult(selected=selected, unavailable=unavailable)
