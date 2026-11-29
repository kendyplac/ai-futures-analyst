"""News intelligence (Stage 8): official public sources, deterministic rule-based analysis. No AI, no signals.

* sources.py - the approved source registry (OKX announcements and system status, Federal Reserve and CFTC
  press releases) with credibility, identity rules, poll floors and terms;
* fetch.py / parse.py / normalize.py - conditional HTTP GET with size, rate and retry limits; safe XML
  (defusedxml) and OKX JSON parsing; text, URL and timestamp normalisation and validation;
* repository.py - items, revisions (nothing overwritten), stories, analyses and source state, point-in-time reads;
* entities.py / analysis.py - symbol extraction with ambiguous-ticker protection, categories, 0-100 scores and
  rule-based direction (``unknown`` by default) with stated evidence; rules are versioned;
* collector.py - one collection run (disabled unless AFA_NEWS_ENABLED=true; nothing is scheduled);
* views.py / api.py / __main__.py - read side, the read-only ``/news`` routes and the CLI.
Only titles, short feed summaries, URLs and provenance are stored - never article text.
"""
