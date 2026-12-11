"""Schema lint: every 招商 AI output schema must be free of money field names.

Usage:
    python3 scripts/lint_schemas.py                 # scan schemas/sai/**/*.json
    python3 scripts/lint_schemas.py <dir-or-file>   # scan something else

Exit code 1 when any schema carries a money field name (price/amount/total/… , *_fen, *_yuan),
so a CI job fails the moment someone adds ``total`` to a schema.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.money_guard import MoneyGuard  # noqa: E402

DEFAULT_TARGET = Path(__file__).resolve().parent.parent / "schemas" / "sai"


def schema_files(target: Path) -> list[Path]:
    if target.is_dir():
        return sorted(path for path in target.rglob("*.json") if path.is_file())
    return [target] if target.is_file() else []


def main(argv: list[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else DEFAULT_TARGET
    guard = MoneyGuard()
    files = schema_files(target)
    if not files:
        print(f"no schema under {target}")
        return 1
    failing = 0
    for path in files:
        try:
            schema = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"{path.name}: FAIL invalid JSON ({exc})")
            failing += 1
            continue
        hits = guard.check_schema(schema)
        print(f"{path.name}: {len(hits)} banned field(s)")
        for hit in hits:
            print(f"  FAIL {hit.path} ({hit.detail})")
        failing += 1 if hits else 0
    print(f"checked={len(files)} failing={failing}")
    return 1 if failing else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
