"""Signals & scoring (Stage 11): explainable, rule-based LONG / SHORT / NO TRADE from the point-in-time inputs of every
analysis stage. Analysis only: nothing is traded, no order is placed, no account is touched.

* inputs.py - one ``as_of`` snapshot of every component through its stage's own interface (technical, derivatives,
  news, macro, AI), each isolated;
* scoring.py - the pure, versioned scoring rules (directional components, cautions, blocks, explanation);
* repository.py - append-only storage of signals with their inputs, parameters and rules version; point-in-time reads;
* service.py - generation (a deliberate operation) and verification (re-computation from the stored snapshot);
* views.py / api.py / __main__.py - read side, the read-only ``/signals`` routes and the CLI (identical JSON).
"""
