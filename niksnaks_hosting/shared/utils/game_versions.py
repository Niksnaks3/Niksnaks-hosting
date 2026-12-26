"""Which of two Minecraft, loader or Bedrock version numbers is the newer one."""

from __future__ import annotations

import re

_LABEL_WEIGHTS = {"snapshot": -4, "pre": -3, "rc": -2, "alpha": -5, "beta": -4}


def _sort_key(value: str) -> tuple:
    parts: list[object] = []
    for token in re.findall(r"\d+|[a-z]+", str(value or "").strip().lower()):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, _LABEL_WEIGHTS.get(token, -1), token))
    return tuple(parts)


def is_version_at_least(candidate: str, current: str) -> bool:
    return _sort_key(candidate) >= _sort_key(current)


def is_version_after(candidate: str, current: str) -> bool:
    return _sort_key(candidate) > _sort_key(current)


def is_version_older(candidate: str, current: str) -> bool:
    """Compares the numbers only, so 1.21 and 1.21.0 are the same. False when either has none."""

    def numbers(value: str) -> list[int]:
        found = [int(part) for part in re.findall(r"\d+", str(value or ""))[:4]]
        return found + [0] * (4 - len(found)) if found else []

    a, b = numbers(candidate), numbers(current)
    return bool(a and b) and a < b
