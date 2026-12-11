"""Money guard for 招商 AI output — S5-SAI-008「AI 不算钱」.

Two layers, both driven by ``config/money_rules.yaml``:

* **Schema layer** – no 招商 AI output schema may carry a money field name
  (``price``/``amount``/``total``/``discount``/``fee``/``cost`` … , ``*_fen``/``*_yuan``).
  ``scripts/lint_schemas.py`` turns a violation into a non-zero exit code.
* **Content layer** – every string value of a model output is scanned for currency symbols
  (¥ ￥ ＄ $ RMB CNY 人民币), digits next to 元/块/万元, ``N 折``, percentage discounts and
  Chinese capitalised amounts. Any hit is ``MONEY_IN_OUTPUT``.

Non-monetary quantities (面积、人数、工位数、月数、日期、楼层、时长、距离、评分) are matched by
unit-based allow rules and never reported. The allow list is unit-based on purpose:
``工位租金 8000 元`` and ``单价 1200 元/个工位`` must still be intercepted, so a nearby business
noun never exempts a price.

Adding or disabling a rule is a YAML edit; no code change is needed.

The rule table is operator-controlled: the host application passes its path at start-up and it is
never uploaded by a user or read from a request body. Rules are compiled once and validated
(pattern length, regex syntax, and a short ReDoS probe on adversarial inputs) so a bad rule fails
the boot instead of stalling the request path.
"""

from __future__ import annotations

import json
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RULES = ROOT / "config" / "money_rules.yaml"
ERROR_CODE = "MONEY_IN_OUTPUT"

# 全角数字/百分号/句点 → 半角，1 字符换 1 字符，所以偏移量不变
_FULLWIDTH = str.maketrans("０１２３４５６７８９％．，", "0123456789%.,")
_CJK = r"\u4e00-\u9fff"
MAX_PATTERN_CHARS = 300
_PROBE_BUDGET_SECONDS = 0.25
_PROBE_INPUTS = ("a" * 26 + "!", "1" * 26 + "x", "ab" * 13 + "!", "(" * 16 + "a" + ")" * 16)


@dataclass(frozen=True)
class Hit:
    """One interception: which layer, where, which rule, and the offending text."""

    layer: str  # "schema" | "content"
    path: str  # "/dimensions[0]/evidence[1]"
    rule_id: str  # "amount_unit" / "forbidden_name_part:price" …
    detail: str
    snippet: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "layer": self.layer,
            "path": self.path,
            "rule": self.rule_id,
            "detail": self.detail,
            "snippet": self.snippet,
        }


class MoneyInOutputError(RuntimeError):
    """Raised by :meth:`MoneyGuard.assert_clean` when an output carries money."""

    def __init__(self, hits: list[Hit], task_type: str) -> None:
        self.hits = list(hits)
        self.task_type = task_type
        super().__init__(f"{ERROR_CODE}: {len(self.hits)} hit(s) in {task_type}")


class MoneyGuard:
    """Schema + content money guard backed by a hot-reloadable YAML rule table."""

    def __init__(self, rules_path: str | Path | None = None) -> None:
        self.rules_path = Path(rules_path) if rules_path else DEFAULT_RULES
        self.rules: dict[str, Any] = {}
        self._content: list[tuple[dict[str, Any], re.Pattern[str]]] = []
        self._allow: list[tuple[dict[str, Any], re.Pattern[str]]] = []
        self.reload()

    # -- lifecycle ---------------------------------------------------------
    def reload(self) -> None:
        """Re-read the rule table (new rules apply without touching code)."""
        raw = yaml.safe_load(self.rules_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"rule table must be a mapping: {self.rules_path}")
        self.rules = raw
        content: list[tuple[dict[str, Any], re.Pattern[str]]] = []
        allow: list[tuple[dict[str, Any], re.Pattern[str]]] = []
        seen: set[str] = set()
        for section, target in (("content_rules", content), ("allow_rules", allow)):
            for rule in raw.get(section, []):
                rule_id = _check_rule_identity(rule, section, seen)
                if rule.get("enabled", True):
                    target.append((rule, _compile_rule(rule, rule_id)))
        self._content = content
        self._allow = allow

    # -- public API --------------------------------------------------------
    def check(self, output_json: Any, task_type: str = "lead_assess") -> list[Hit]:
        """Return every money hit in a model output (schema layer first, then content)."""
        hits = self.check_schema(output_json, task_type=task_type)
        for path, value in _strings(output_json):
            text = value.translate(_FULLWIDTH)
            allowed = self._allow_spans(text)
            for rule, pattern in self._content:
                for match in pattern.finditer(text):
                    if _covered(match.start(), match.end(), allowed):
                        continue
                    snippet = text[match.start() : match.end()]
                    hits.append(
                        Hit(
                            layer="content",
                            path=path or "<root>",
                            rule_id=str(rule["id"]),
                            detail=f"{rule.get('label', rule['id'])}: 「{snippet}」 @{match.start()}",
                            snippet=snippet,
                        )
                    )
        return hits

    def is_clean(self, output_json: Any, task_type: str = "lead_assess") -> bool:
        return not self.check(output_json, task_type=task_type)

    def assert_clean(self, output_json: Any, task_type: str = "lead_assess") -> None:
        """Raise :class:`MoneyInOutputError` instead of returning hits."""
        hits = self.check(output_json, task_type=task_type)
        if hits:
            raise MoneyInOutputError(hits, task_type)

    def check_schema(
        self, schema: Any, path: str = "", task_type: str | None = None
    ) -> list[Hit]:
        """Walk a JSON Schema (or an output object) and flag money field names."""
        names = self._forbidden_names(task_type)
        suffixes = tuple(str(s).lower() for s in self.rules.get("forbidden_suffixes", []))
        hits: list[Hit] = []
        if isinstance(schema, dict):
            for key, value in schema.items():
                hit = _field_hit(str(key), path, names, suffixes)
                if hit is not None:
                    hits.append(hit)
                hits.extend(self.check_schema(value, _child(path, str(key)), task_type))
        elif isinstance(schema, list):
            for index, value in enumerate(schema):
                hits.extend(self.check_schema(value, f"{path}[{index}]", task_type))
        return hits

    # -- internals ---------------------------------------------------------
    def _forbidden_names(self, task_type: str | None) -> tuple[str, ...]:
        names = [str(name) for name in self.rules.get("forbidden_name_parts", [])]
        if task_type:
            profile = (self.rules.get("task_profiles") or {}).get(task_type) or {}
            names.extend(str(name) for name in profile.get("extra_forbidden_name_parts", []))
        return tuple(names)

    def _allow_spans(self, text: str) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        for _rule, pattern in self._allow:
            spans.extend((match.start(), match.end()) for match in pattern.finditer(text))
        return spans


def _check_rule_identity(rule: dict[str, Any], section: str, seen: set[str]) -> str:
    rule_id = rule.get("id")
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise ValueError(f"{section}: every rule needs a non-empty id")
    rule_id = rule_id.strip()
    if rule_id in seen:
        raise ValueError(f"duplicate rule id: {rule_id}")
    seen.add(rule_id)
    return rule_id


def _compile_rule(rule: dict[str, Any], rule_id: str) -> re.Pattern[str]:
    """Compile and sanity-check one rule so a bad pattern fails at boot, not under load."""
    pattern = rule.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError(f"rule {rule_id}: pattern must be a non-empty string")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise ValueError(f"rule {rule_id}: pattern longer than {MAX_PATTERN_CHARS} characters")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"rule {rule_id}: invalid regex: {exc}") from exc
    for probe in _PROBE_INPUTS:
        started = time.perf_counter()
        compiled.search(probe)
        if time.perf_counter() - started > _PROBE_BUDGET_SECONDS:
            raise ValueError(f"rule {rule_id}: pattern looks catastrophic (ReDoS probe)")
    return compiled


def _child(path: str, key: str) -> str:
    return f"{path}/{key}" if path else key


def _field_hit(key: str, path: str, names: tuple[str, ...], suffixes: tuple[str, ...]) -> Hit | None:
    """One banned-field decision for a single key (English words, Chinese substrings, suffixes)."""
    normalised = unicodedata.normalize("NFKC", key).strip()
    if not normalised:
        return None
    lowered = normalised.lower()
    parts = _name_parts(normalised)
    for name in names:
        wanted = name.lower()
        hit = wanted in parts if _is_ascii(wanted) else wanted in lowered
        if hit:
            return Hit(
                layer="schema",
                path=_child(path, key),
                rule_id=f"forbidden_name:{wanted}",
                detail=f"字段名 {key} 属于金额字段（命中 {wanted}）",
                snippet=key,
            )
    for suffix in suffixes:
        if lowered.endswith(suffix):
            return Hit(
                layer="schema",
                path=_child(path, key),
                rule_id=f"forbidden_suffix:{suffix}",
                detail=f"字段名 {key} 以金额后缀 {suffix} 结尾",
                snippet=key,
            )
    return None


def _name_parts(name: str) -> set[str]:
    """Split a field name into words: ``unitPrice`` → {unitprice, unit, price}."""
    parts: set[str] = set()
    for chunk in re.split(rf"[^0-9A-Za-z{_CJK}]+", name):
        if not chunk:
            continue
        parts.add(chunk)
        parts.update(token.lower() for token in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", chunk))
    return parts


def _is_ascii(text: str) -> bool:
    return text.isascii()


def _covered(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    """True when a hit lies entirely inside an allow-list span (面积 300 平方米 …)."""
    return any(span_start <= start and end <= span_end for span_start, span_end in spans)


def _strings(node: Any, path: str = "") -> list[tuple[str, str]]:
    """Every string value in a JSON document, with its JSON path."""
    pairs: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            pairs.extend(_strings(value, _child(path, str(key))))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            pairs.extend(_strings(value, f"{path}[{index}]"))
    elif isinstance(node, str):
        pairs.append((path, node))
    return pairs


def main(argv: list[str] | None = None) -> int:
    """CLI: ``python -m app.money_guard output.json [--task lead_assess] [--rules path]``."""
    args = list(sys.argv[1:] if argv is None else argv)
    task_type = "lead_assess"
    rules_path: str | None = None
    files: list[str] = []
    while args:
        arg = args.pop(0)
        if arg == "--task" and args:
            task_type = args.pop(0)
        elif arg == "--rules" and args:
            rules_path = args.pop(0)
        elif arg in {"-h", "--help"}:
            print(main.__doc__ or "")
            return 0
        else:
            files.append(arg)
    if not files:
        print("usage: python -m app.money_guard <output.json> [--task T] [--rules R]", file=sys.stderr)
        return 2

    guard = MoneyGuard(rules_path)
    status = 0
    for name in files:
        try:
            raw = sys.stdin.read() if name == "-" else Path(name).read_text(encoding="utf-8")
            output = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"cannot read {name}: {exc}", file=sys.stderr)
            return 2
        hits = guard.check(output, task_type=task_type)
        print(
            json.dumps(
                {
                    "file": name,
                    "task_type": task_type,
                    "ok": not hits,
                    "error_code": None if not hits else ERROR_CODE,
                    "hits": [hit.as_dict() for hit in hits],
                },
                ensure_ascii=False,
            )
        )
        status = status or (1 if hits else 0)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
