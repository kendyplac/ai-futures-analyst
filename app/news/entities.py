"""Currency / symbol extraction (Stage 8). Pure, deterministic, conservative.

Match types and their strength (how sure the match names that currency, 0-100):
* ``instrument`` 95 - a trading pair or instrument id: ``BTC-USDT-SWAP``, ``GRVT/USD``, ``ETH-USDC``;
* ``cashtag`` 95 - ``$BTC``;
* ``exchange_ticker`` 90 - an upper-case ticker in the title of an OKX listing or delisting announcement
  (the exchange names the traded assets itself, e.g. "OKX to delist DORA, ICX and ELF spot trading pairs");
* ``name`` 85 - a whole-word, unambiguous name ("bitcoin", "solana"); the longest name wins ("bitcoin cash");
* ``ticker`` 70 - a bare upper-case ticker from ``CURRENCIES`` that is not ambiguous.
Ambiguous tickers (``AMBIGUOUS_TICKERS``: common words or abbreviations such as OP, LINK, NEAR, ONE, GAS, AI)
are never matched bare - only as a cashtag, an instrument or an OKX listing/delisting ticker.
Lower-case tickers ("eth") are not matched. Relevance per location: title 100 (ticker 80), summary 50.
"""

import re
from dataclasses import dataclass

# ticker -> unambiguous whole-word names (lower case). Kept deliberately small and conservative.
CURRENCIES: dict[str, tuple[str, ...]] = {
    "BTC": ("bitcoin",), "ETH": ("ethereum", "ether"), "SOL": ("solana",), "XRP": (), "BNB": (),
    "DOGE": ("dogecoin",), "ADA": ("cardano",), "AVAX": (), "TRX": (), "LTC": ("litecoin",),
    "BCH": ("bitcoin cash",), "ETC": ("ethereum classic",), "LINK": ("chainlink",), "DOT": ("polkadot",),
    "SHIB": ("shiba inu",), "PEPE": (), "SUI": (), "APT": ("aptos",), "ARB": ("arbitrum",), "OP": (),
    "TON": ("toncoin",), "XLM": (), "HBAR": ("hedera",), "FIL": ("filecoin",), "UNI": ("uniswap",), "AAVE": (),
    "NEAR": (), "ATOM": (), "INJ": ("injective",), "TIA": ("celestia",), "WLD": ("worldcoin",),
    "USDT": ("tether",), "USDC": (),
}
AMBIGUOUS_TICKERS = frozenset({
    "OP", "TON", "NEAR", "ATOM", "LINK", "DOT", "UNI", "SUI", "APT", "ARB", "INJ", "TIA", "WLD", "ONE", "GAS", "SUN",
    "AI", "ID", "IO", "ME", "ZK", "T", "X", "S", "ACE", "MASK", "SAND", "CAT", "DOG", "WIN", "HOT", "KEY", "MOVE",
    "PEOPLE", "SUPER", "MAGIC", "BOND", "GOAT", "TRUMP", "ETC", "FIL", "ADA",
})
# Upper-case words in OKX announcement titles that are not traded assets.
_OKX_STOPWORDS = frozenset({
    "OKX", "USD", "USDT", "USDC", "EUR", "API", "US", "AUS", "EU", "EEA", "UK", "UTC", "INC", "LLC", "LTD", "SPOT",
    "SWAP", "FUTURES", "PERP", "NFT", "KYC", "AML", "P2P", "VIP", "APR", "APY", "ETF", "DEX", "CEX", "FAQ", "IP", "TBD",
    "AND", "OR", "TO", "FOR", "OF", "THE", "IN", "ON", "NEW", "IMPORTANT", "NOTICE", "UPDATE",
})
STRENGTH = {"instrument": 95, "cashtag": 95, "exchange_ticker": 90, "name": 85, "ticker": 70}
MAX_SYMBOLS = 20

_INSTRUMENT = re.compile(r"\b([A-Z0-9]{2,15})[-/](?:USDT|USDC|USD|EUR|BTC|ETH)(?:-SWAP)?\b")
_CASHTAG = re.compile(r"(?<![\w$])\$([A-Z][A-Z0-9]{1,14})\b")
_UPPER = re.compile(r"\b[A-Z][A-Z0-9]{1,14}\b")
_NAMES = sorted(((name, ticker) for ticker, names in CURRENCIES.items() for name in names), key=lambda x: -len(x[0]))


@dataclass(frozen=True, slots=True)
class SymbolMatch:
    currency: str
    match_type: str
    location: str  # "title" | "summary"
    matched_text: str
    strength: int
    relevance: int


def _relevance(location: str, match_type: str) -> int:
    if location == "summary":
        return 50
    return 80 if match_type == "ticker" else 100


def _scan(text: str, location: str, *, exchange_tickers: bool) -> list[SymbolMatch]:
    out: list[SymbolMatch] = []

    def add(currency: str, match_type: str, matched: str) -> None:
        out.append(SymbolMatch(currency, match_type, location, matched[:64], STRENGTH[match_type],
                               _relevance(location, match_type)))

    covered: list[tuple[int, int]] = []
    for m in _INSTRUMENT.finditer(text):
        add(m.group(1), "instrument", m.group(0))
        covered.append(m.span())
    for m in _CASHTAG.finditer(text):
        add(m.group(1), "cashtag", m.group(0))
        covered.append(m.span())
    lowered = text.lower()
    taken = [False] * len(text)
    for name, ticker in _NAMES:
        for m in re.finditer(rf"\b{re.escape(name)}\b", lowered):
            if not any(taken[m.start():m.end()]):
                add(ticker, "name", text[m.start():m.end()])
                taken[m.start():m.end()] = [True] * (m.end() - m.start())
    for m in _UPPER.finditer(text):
        if any(a <= m.start() < b for a, b in covered):
            continue
        token = m.group(0)
        if exchange_tickers and token not in _OKX_STOPWORDS and not token.isdigit():
            add(token, "exchange_ticker", token)
        elif token in CURRENCIES and token not in AMBIGUOUS_TICKERS:
            add(token, "ticker", token)
    return out


def extract(title: str, summary: str, *, exchange_listing: bool = False) -> list[SymbolMatch]:
    """The strongest match per currency (title before summary), at most ``MAX_SYMBOLS``, in a stable order.
    ``exchange_listing``: the item is an OKX listing / delisting announcement (enables ``exchange_ticker``)."""
    best: dict[str, SymbolMatch] = {}
    for match in (*_scan(title, "title", exchange_tickers=exchange_listing),
                  *_scan(summary, "summary", exchange_tickers=False)):
        current = best.get(match.currency)
        if current is None or (match.relevance, match.strength) > (current.relevance, current.strength):
            best[match.currency] = match
    ranked = sorted(best.values(), key=lambda m: (-m.relevance, -m.strength, m.currency))
    return ranked[:MAX_SYMBOLS]
