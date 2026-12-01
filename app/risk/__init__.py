"""Risk management (Stage 12.5): a deterministic, versioned risk assessment of stored LONG / SHORT signals - proposed
stop, mathematical targets, reward/risk after assumed fees, vetoes and (only with explicitly supplied account inputs)
position sizing within leverage and exposure caps. It never creates a direction and never trades.

``engine`` (pure rules ``risk-rules-1``), ``inputs`` (point-in-time snapshot), ``repository`` (append-only storage),
``service`` (assess / verify), ``views`` + ``api`` (read-only ``/risk/*``) and ``__main__`` (CLI).
"""
