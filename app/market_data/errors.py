"""Exchange failure categories.

Every failure to obtain data is reported with an explicit category so callers
(and humans reading the API) can tell *why* data is missing. No category ever
means "data was retrieved anyway".
"""

from enum import StrEnum


class FailureCategory(StrEnum):
    REGIONAL_RESTRICTION = "regional_restriction"  # HTTP 451: blocked by location
    ACCESS_DENIED = "access_denied"  # HTTP 403 (WAF / forbidden)
    IP_BANNED = "ip_banned"  # HTTP 418: temporary IP ban after rate-limit abuse
    RATE_LIMITED = "rate_limited"  # HTTP 429
    TIMEOUT = "timeout"
    NETWORK = "network"  # DNS / connection / proxy / TLS failure
    SERVER_ERROR = "server_error"  # HTTP 5xx
    HTTP_ERROR = "http_error"  # other HTTP 4xx
    MALFORMED_RESPONSE = "malformed_response"  # unparsable or invalid payload
    UNSUPPORTED = "unsupported"  # e.g. timeframe the adapter cannot map


PUBLIC_MESSAGES = {
    FailureCategory.REGIONAL_RESTRICTION: "The exchange refuses requests from this server's region.",
    FailureCategory.ACCESS_DENIED: "The exchange denied access (HTTP 403).",
    FailureCategory.IP_BANNED: "The exchange temporarily banned this IP for excessive requests.",
    FailureCategory.RATE_LIMITED: "The exchange rate limit was hit and retries were exhausted.",
    FailureCategory.TIMEOUT: "The exchange did not respond in time.",
    FailureCategory.NETWORK: "A network error prevented reaching the exchange.",
    FailureCategory.SERVER_ERROR: "The exchange reported a server error.",
    FailureCategory.HTTP_ERROR: "The exchange rejected the request.",
    FailureCategory.MALFORMED_RESPONSE: "The exchange returned data that failed validation.",
    FailureCategory.UNSUPPORTED: "The requested operation is not supported by this adapter.",
}

# Failures that will not fix themselves by retrying or by trying the next symbol.
FATAL_FOR_RUN = frozenset({FailureCategory.REGIONAL_RESTRICTION, FailureCategory.IP_BANNED})


class ExchangeError(Exception):
    """Raised when exchange data could not be obtained or did not validate."""

    def __init__(
        self,
        category: FailureCategory,
        detail: str = "",
        *,
        http_status: int | None = None,
        attempts: int = 1,
    ) -> None:
        super().__init__(f"{category.value}: {detail}" if detail else category.value)
        self.category = category
        self.detail = detail
        self.http_status = http_status
        self.attempts = attempts

    @property
    def public_message(self) -> str:
        return PUBLIC_MESSAGES[self.category]
