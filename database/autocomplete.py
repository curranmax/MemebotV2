from __future__ import annotations

from collections.abc import Iterable
import heapq

import edit_distance

AUTOCOMPLETE_LIMIT = 25
CHOICE_MAX_LENGTH = 100

_EDIT_DISTANCE_OPTIONS = edit_distance.Options(
    edit_distance_type=edit_distance.Options.WORD,
    char_distance_type=edit_distance.Options.CHAR_KEYBOARD_DISTANCE,
    ignore_case=True,
)


def _dedupe_candidates(candidates: Iterable[str | None]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in candidates:
        if item is None:
            continue
        text = str(item).strip()
        if not text:
            continue
        norm = text.casefold()
        if norm not in seen:
            seen.add(norm)
            cleaned.append(text)
    return cleaned


def rank_single(
    candidates: Iterable[str | None],
    current: str,
    limit: int = AUTOCOMPLETE_LIMIT,
) -> list[str]:
    """Return up to ``limit`` (capped at 25) best-matching single values."""
    cap = max(0, min(limit, AUTOCOMPLETE_LIMIT))
    if cap == 0:
        return []

    unique = _dedupe_candidates(candidates)
    if not unique:
        return []

    query = current.strip()
    if not query:
        return sorted(unique, key=lambda s: s.casefold())[:cap]

    scored = (
        (edit_distance.compute(query, val, _EDIT_DISTANCE_OPTIONS), val.casefold(), val)
        for val in unique
    )
    return [val for _, _, val in heapq.nsmallest(cap, scored)]


def rank_list(
    candidates: Iterable[str | None],
    current: str,
    limit: int = AUTOCOMPLETE_LIMIT,
    allow_prefix: bool = False,
) -> list[str]:
    """Return autocomplete suggestions for a comma-separated list input.

    Commits everything before the final comma and fuzzy-matches only the active
    trailing token, excluding values already present in the committed prefix.
    When ``allow_prefix=True``, preserves a leading ``+`` or ``-`` modifier on
    the active token (for incremental `/update` edits).
    """
    cap = max(0, min(limit, AUTOCOMPLETE_LIMIT))
    if cap == 0:
        return []

    unique = _dedupe_candidates(candidates)
    if not unique:
        return []

    parts = current.split(",")
    committed = [p.strip() for p in parts[:-1] if p.strip()]
    active_raw = parts[-1].strip()

    modifier = ""
    active_query = active_raw
    if allow_prefix and active_raw and active_raw[0] in ("+", "-"):
        modifier = active_raw[0]
        active_query = active_raw[1:].strip()

    # Track already-selected base values so we don't suggest duplicates
    used_norms: set[str] = set()
    for token in committed:
        base = token[1:].strip() if (allow_prefix and token[0] in ("+", "-")) else token
        if base:
            used_norms.add(base.casefold())

    remaining = [val for val in unique if val.casefold() not in used_norms]
    if not remaining:
        if committed:
            joined = ", ".join(committed)
            return [joined] if len(joined) <= CHOICE_MAX_LENGTH else []
        return []

    ranked = rank_single(remaining, active_query, limit=cap)
    prefix = ", ".join(committed) + ", " if committed else ""

    suggestions: list[str] = []
    for candidate in ranked:
        full = f"{prefix}{modifier}{candidate}"
        if len(full) <= CHOICE_MAX_LENGTH:
            suggestions.append(full)
        if len(suggestions) >= cap:
            break
    return suggestions
