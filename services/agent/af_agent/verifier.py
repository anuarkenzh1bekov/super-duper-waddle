"""Response text with no invented numbers.

LLM writes text with ``{{result_id:path}}`` placeholders. The code fills in values from tool results.
Any digit outside a placeholder, or a reference to an unknown result, rejects the text.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from af_common.hashing import stable_hash

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_-]+)\s*:\s*(\$(?:\.[A-Za-z0-9_]+|\[\d+\])+)\s*\}\}")


class VerifyError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def result_id(tool: str, args: Mapping[str, Any], scope: Mapping[str, Any], corrections_version: Any) -> str:
    """Deterministic result id: the same request gives the same id."""
    return stable_hash({"tool": tool, "args": args, "scope": scope, "v": corrections_version})[:16]


def lookup(data: Any, path: str) -> Any:
    cur = data
    for key, idx in re.findall(r"\.([A-Za-z0-9_]+)|\[(\d+)\]", path):
        try:
            cur = cur[key] if key else cur[int(idx)]
        except (KeyError, IndexError, TypeError) as e:
            raise VerifyError("path_not_found", path) from e
    return cur


def _fmt(v: Any) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    return str(int(v)) if float(v).is_integer() else f"{v:.1f}"


def render(template: str, results: Mapping[str, Mapping[str, Any]]) -> str:
    """Substitute the numbers. Raises VerifyError if the text has bare digits or broken references."""
    bare = PLACEHOLDER.sub("", template)
    if re.search(r"\d", bare):
        raise VerifyError("bare_number")
    if "{{" in bare or "}}" in bare:
        raise VerifyError("malformed_placeholder")

    def sub(m: re.Match) -> str:
        rid, path = m.group(1), m.group(2)
        if rid not in results:
            raise VerifyError("unknown_result", rid)
        return _fmt(lookup(results[rid], path))

    return PLACEHOLDER.sub(sub, template)
