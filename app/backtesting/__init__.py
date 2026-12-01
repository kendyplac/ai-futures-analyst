"""Historical backtesting (Stage 13): point-in-time replay of the PRODUCTION signal and risk engines, deterministic
trade simulation with assumed costs, portfolio accounting on a hypothetical account, metrics with uncertainty,
chronological splits, rule analysis, reproducible stored runs. Hypothetical only: nothing is traded.

``config`` (validated run configuration, cost scenarios), ``replay`` (decisions), ``simulator`` (one trade),
``portfolio`` (shared account), ``metrics`` / ``analysis`` (results), ``repository`` / ``service`` (runs, hashing,
verification), ``views`` + ``api`` (read-only ``/backtests/*``) and ``__main__`` (CLI).
"""
