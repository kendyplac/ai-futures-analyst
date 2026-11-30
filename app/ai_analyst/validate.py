"""Deterministic checks of model outputs against their inputs (Stage 10). Pure: no I/O.

After the schema (provider + Pydantic) and the content guard, an output is checked against what it was given:
* news: every asset's ``evidence`` must be words copied from the item's title or summary (case and whitespace
  ignored), and the asset must be named in it - its ticker as a word, a cashtag, an instrument id, or one of the
  Stage 8 unambiguous names (``app.news.entities.CURRENCIES``, e.g. "bitcoin" for BTC). An asset that fails is
  dropped and recorded under ``violations`` (status ``partial``);
* commentary: every observation's ``evidence`` must be paths that exist in the input snapshot, under the
  component the observation names, and that component must have been available. An observation that fails is
  dropped and recorded (status ``partial``); if none of the observations survives, the output is rejected.
Numbers written in free text are not machine-checked; the evidence paths are.
"""

import re
from typing import Any

from app.news.entities import CURRENCIES

_TICKER = re.compile(r"^[A-Z0-9]{2,15}$")
_PATH_PART = re.compile(r"([^.\[\]]+)|\[(\d+)\]")
_MISSING = object()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def _names_asset(symbol: str, evidence: str) -> bool:
    if re.search(rf"(?<![A-Za-z0-9])\$?{re.escape(symbol)}(?![A-Za-z0-9])", evidence):
        return True
    low = _norm(evidence)
    return any(re.search(rf"\b{re.escape(name)}\b", low) for name in CURRENCIES.get(symbol, ()))


def check_news(output: dict[str, Any], *, title: str, summary: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(output with only verified assets, violations)."""
    source = _norm(f"{title} \n {summary}")
    kept, violations, seen = [], [], set()
    for i, asset in enumerate(output.get("assets") or []):
        symbol = str(asset.get("symbol") or "").strip().upper()
        evidence = str(asset.get("evidence") or "")
        reason = None
        if not _TICKER.fullmatch(symbol):
            reason = "symbol_format"
        elif not evidence.strip() or _norm(evidence) not in source:
            reason = "evidence_not_in_text"
        elif not _names_asset(symbol, evidence):
            reason = "asset_not_named_in_evidence"
        elif symbol in seen:
            reason = "duplicate_asset"
        if reason is not None:
            violations.append({"field": f"assets[{i}]", "rule": reason, "symbol": symbol[:20]})
            continue
        seen.add(symbol)
        kept.append({"symbol": symbol, "evidence": evidence.strip()})
    return {**output, "assets": kept}, violations


def resolve(snapshot: Any, path: str) -> Any:
    """The value at ``a.b[0].c`` (or ``a.b.0.c``) in the snapshot, or ``_MISSING``."""
    node = snapshot
    if not path or not isinstance(path, str):
        return _MISSING
    for name, index in _PATH_PART.findall(path):
        key = index or name
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(node, list) and key.isdigit() and int(key) < len(node):
            node = node[int(key)]
        else:
            return _MISSING
    return node


def path_exists(snapshot: Any, path: str) -> bool:
    return resolve(snapshot, path) is not _MISSING


def check_commentary(output: dict[str, Any], snapshot: dict[str, Any]) -> tuple[dict[str, Any] | None,
                                                                              list[dict[str, Any]]]:
    """(output with only supported observations - None when none survives -, violations)."""
    components = snapshot.get("components") or {}
    kept, violations = [], []
    observations = output.get("observations") or []
    for i, obs in enumerate(observations):
        name = obs.get("component")
        comp = components.get(name)
        paths = [p for p in (obs.get("evidence") or []) if isinstance(p, str)]
        reason, detail = None, None
        if comp is None or comp.get("status") != "available":
            reason = "component_unavailable"
        elif not paths:
            reason = "no_evidence"
        else:
            prefix = f"components.{name}"
            for p in paths:
                if not (p == prefix or p.startswith((prefix + ".", prefix + "["))):
                    reason, detail = "evidence_wrong_component", p
                    break
                if not path_exists(snapshot, p):
                    reason, detail = "evidence_unresolved", p
                    break
        if reason is not None:
            violations.append({"field": f"observations[{i}]", "rule": reason, "component": name,
                               **({"path": detail[:200]} if detail else {})})
            continue
        kept.append(obs)
    if observations and not kept:
        return None, violations
    return {**output, "observations": kept}, violations
