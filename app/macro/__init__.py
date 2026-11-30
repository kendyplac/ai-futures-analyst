"""Macro calendar & event risk intelligence (Stage 9): official public sources, deterministic rules. No AI, no
signals, no price prediction.

* sources.py - the verified source registry (Federal Reserve Board calendar and FOMC target range changes);
* parse.py / normalize.py - calendar JSON and rate-table parsing; canonical names, stable event identity and US
  Eastern -> UTC conversion (DST-exact);
* repository.py - events, revisions (nothing overwritten), analyses and source state, point-in-time reads;
* analysis.py - taxonomy: category, importance, BTC relevance and market-wide flag with stated rules (versioned);
* risk.py - event risk windows, status and explainable risk scores; direction is always ``unknown``;
* collector.py - one collection run (disabled unless AFA_MACRO_ENABLED=true; nothing is scheduled);
* views.py / api.py / __main__.py - read side, the read-only ``/macro`` routes and the CLI (identical JSON).
"""
