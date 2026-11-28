"""Derivatives market data (Stage 7): funding, open interest, long/short ratios, liquidations.

Public, read-only exchange data. Stage 7.0 is the foundation only - units (units.py), the time
model and validated records (models.py), the dataset registry (schemas.py), point-in-time
persistence (repository.py) and freshness/coverage (freshness.py). Nothing here collects data,
calls an exchange, produces signals or trades. Exchange requests in later stages go through the
existing adapters (shared HTTP client, retries, rate limiter, CancelToken).
"""
