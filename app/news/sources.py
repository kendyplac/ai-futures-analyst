"""Source registry (Stage 8): the approved public sources and how each is read. Plain data, no I/O.

Only official, keyless sources whose access AND terms were verified are listed (docs/NEWS.md, "Sources"):
* OKX announcements and system status: OKX public API v5 (documented). Keyless announcement results are
  "restricted based on your request IP", so what is collected depends on where the collector runs.
* Federal Reserve press releases (all / monetary policy): "information on Board's website is in the public
  domain and may be copied and distributed without permission".
* CFTC press releases (general / enforcement): "Government information at the CFTC website is in the public
  domain"; the CFTC asks for acknowledgement, which ``attribution`` carries into every response.
Excluded (licence, terms or access not verified): Decrypt, Cointelegraph, CoinDesk, The Block, Bitcoin
Magazine, BLS, Binance, Ethereum Foundation blog, Bitcoin Core, SEC (needs a contact-bearing User-Agent).

``identity`` - how an item's stable id is formed (``normalize.item_id``):
* ``guid``: the feed's guid (verified for the Fed and CFTC feeds: one unique guid per release, equal to its
  URL; a release listed in both Fed feeds has the same guid in both);
* ``url``: the announcement URL (OKX announcements have no id field);
* ``okx_status``: system + service type + begin time (OKX maintenance events have no id field).
"""

from dataclasses import dataclass

KINDS = ("rss", "okx_announcements", "okx_status")
IDENTITIES = ("guid", "url", "okx_status")


@dataclass(frozen=True, slots=True)
class Source:
    id: str
    kind: str
    publisher: str  # sources of one publisher are not independent corroboration of each other
    name: str
    url: str
    credibility: int  # 0-100, static per source with its reason
    credibility_reason: str
    identity: str
    min_poll_seconds: int  # the source's own floor; the effective interval is max(this, news_min_poll_seconds)
    default_category: str | None  # the feed's own scope (a fact about the feed), e.g. "monetary policy"
    attribution: str
    terms: str

    def __post_init__(self) -> None:
        if self.kind not in KINDS or self.identity not in IDENTITIES or not 0 <= self.credibility <= 100:
            raise ValueError(f"invalid source definition {self.id!r}")

    def as_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "publisher": self.publisher, "name": self.name, "url": self.url,
                "credibility": self.credibility, "credibility_reason": self.credibility_reason,
                "min_poll_seconds": self.min_poll_seconds, "default_category": self.default_category,
                "attribution": self.attribution, "terms": self.terms}


_OFFICIAL = "official primary source (the publisher announces its own decisions)"
_PUBLIC_DOMAIN_FED = "Federal Reserve Board website: public domain, may be copied and distributed without permission"
_PUBLIC_DOMAIN_CFTC = "CFTC website: government information in the public domain; acknowledgement requested"
_OKX_TERMS = ("OKX public REST API v5, keyless; announcement results are restricted by the request IP (regional "
              "differences), documented rate limits respected")

SOURCES: dict[str, Source] = {s.id: s for s in (
    Source("okx_announcements", "okx_announcements", "okx", "OKX announcements",
           "https://www.okx.com/api/v5/support/announcements", 95, _OFFICIAL, "url", 300, None,
           "Source: OKX announcements", _OKX_TERMS + "; 5 requests per 2 s per IP"),
    Source("okx_system_status", "okx_status", "okx", "OKX system status (maintenance)",
           "https://www.okx.com/api/v5/system/status", 95, _OFFICIAL, "okx_status", 300, "exchange_operations",
           "Source: OKX system status", _OKX_TERMS + "; 1 request per 5 s"),
    Source("fed_press_all", "rss", "federal_reserve", "Federal Reserve Board press releases (all)",
           "https://www.federalreserve.gov/feeds/press_all.xml", 95, _OFFICIAL, "guid", 600, None,
           "Source: Board of Governors of the Federal Reserve System", _PUBLIC_DOMAIN_FED),
    Source("fed_press_monetary", "rss", "federal_reserve", "Federal Reserve Board press releases (monetary policy)",
           "https://www.federalreserve.gov/feeds/press_monetary.xml", 95, _OFFICIAL, "guid", 600,
           "macro_policy", "Source: Board of Governors of the Federal Reserve System", _PUBLIC_DOMAIN_FED),
    Source("cftc_press_general", "rss", "cftc", "CFTC press releases (general)",
           "https://www.cftc.gov/RSS/RSSGP/rssgp.xml", 95, _OFFICIAL, "guid", 1800, None,
           "Source: U.S. Commodity Futures Trading Commission", _PUBLIC_DOMAIN_CFTC + "; feed cache max-age 1800 s"),
    Source("cftc_press_enforcement", "rss", "cftc", "CFTC press releases (enforcement)",
           "https://www.cftc.gov/RSS/RSSENF/rssenf.xml", 95, _OFFICIAL, "guid", 1800, "regulation_enforcement",
           "Source: U.S. Commodity Futures Trading Commission", _PUBLIC_DOMAIN_CFTC + "; feed cache max-age 1800 s"),
)}
