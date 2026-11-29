"""Derivatives market data (Stage 7): funding, open interest, long/short ratios, liquidations.

Public, read-only exchange data (no keys, no orders, no signals, no trades):
* Stage 7.0 foundation - units (units.py), the time model and validated records (models.py), the
  dataset registry (schemas.py), point-in-time persistence (repository.py), freshness (freshness.py);
* Stages 7.1-7.4 collectors and read views - funding.py, open_interest.py, long_short.py,
  liquidations.py (+ *_analytics.py). The collectors run only on explicit commands with
  AFA_DERIVATIVES_ENABLED=true; nothing is scheduled. Exchange requests go through the existing
  adapters (shared HTTP client, retries, rate limiter, CancelToken);
* Stage 7.5 horizon analytics (pure: alignment.py, horizon_change.py, oi_price.py,
  long_short_changes.py, funding_changes.py, liquidation_windows.py) and their database read side
  (horizon_views.py), exposed read-only by api.py and the ``overview`` command of __main__.py.
"""
