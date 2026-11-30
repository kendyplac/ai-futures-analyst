"""AI analyst (Stage 10): LLM news classification and instrument commentary with schema-validated output, hard cost
limits and no trading authority. Analysis only: nothing here can place, size or recommend a trade.

* llm.py - the language-model client (official Anthropic SDK, structured outputs, refusal fallback, error mapping);
* schemas.py / prompts.py - the output schemas (no order, price-direction or probability fields) and the versioned
  prompts (data passed as delimited, untrusted JSON);
* guard.py / validate.py - the content guard (trade instructions, price predictions, probability claims reject an
  output) and the evidence checks against the inputs;
* pricing.py / budget.py - cost estimation and the per-run, size, daily-token and daily-cost limits;
* repository.py - model requests (runs), classifications and commentaries, point-in-time reads;
* service.py - the two jobs: news classification (Stage 8 inputs) and commentary (Stage 7.5 / 8 / 9 inputs at one
  as_of, each component isolated); disabled unless AFA_AI_ENABLED=true; nothing is scheduled;
* views.py / api.py / __main__.py - read side, the read-only ``/ai`` routes and the CLI (identical JSON).
"""
