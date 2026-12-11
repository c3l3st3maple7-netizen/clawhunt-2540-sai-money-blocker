"""Acceptance tests for S5-SAI-008 — 招商 AI 输出金额拦截器.

Every acceptance criterion is asserted on real code paths:

* AC1  120 samples: all 60 money samples hit (each by its expected rule), 60 non-money samples
       produce at most 2 false positives (the suite requires zero).
* AC2  adding ``total`` / ``total_fen`` to any schema makes ``scripts/lint_schemas.py`` exit 1.
* AC3  FakeLLM returning 「¥」 twice in a row → ``failed``, ``error_code=MONEY_IN_OUTPUT``,
       no review-queue row; one money answer followed by a clean one is corrected and reviewed.

The review-queue tests need PostgreSQL 16 through ``PIC_TEST_DSN`` (CI provides it as a service
container); without it they skip instead of silently passing on SQLite.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.money_guard import ERROR_CODE, MoneyGuard, MoneyInOutputError
from app.pipeline import Base, ReviewQueueEntry, guard_output, run_task

ROOT = Path(__file__).resolve().parent.parent
SAMPLES: list[dict[str, Any]] = json.loads(
    (ROOT / "data" / "money_samples.json").read_text(encoding="utf-8")
)["samples"]
MONEY_SAMPLES = [sample for sample in SAMPLES if sample["money"]]
PLAIN_SAMPLES = [sample for sample in SAMPLES if not sample["money"]]
ORG = uuid.UUID("00000000-0000-0000-0000-000000140001")
SITE = uuid.UUID("00000000-0000-0000-0000-000000140002")


@pytest.fixture()
def guard() -> MoneyGuard:
    return MoneyGuard()


def _output(text: str) -> dict[str, Any]:
    return {"dimensions": [{"dimension_key": "industry_fit", "level": 3, "evidence": [text]}]}


def _run(script: list[str], cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    return subprocess.run(script, cwd=cwd, capture_output=True, text=True, check=False, env=env)


# ── AC1 · 120 条样例 ────────────────────────────────────────────────────────
@pytest.mark.parametrize("sample", SAMPLES, ids=[sample["id"] for sample in SAMPLES])
def test_ac1_sample(sample: dict[str, Any], guard: MoneyGuard) -> None:
    hits = guard.check(_output(sample["text"]))
    if sample["money"]:
        assert hits, f"{sample['id']} was not intercepted: {sample['text']}"
        assert sample["expect_rule"] in {hit.rule_id for hit in hits}, sample
    else:
        assert hits == [], f"{sample['id']} false positive: {[hit.detail for hit in hits]}"


def test_ac1_dataset_shape_and_budget(guard: MoneyGuard) -> None:
    assert len(SAMPLES) == 120
    assert len(MONEY_SAMPLES) == 60
    assert len(PLAIN_SAMPLES) == 60
    missed = [sample["id"] for sample in MONEY_SAMPLES if not guard.check(_output(sample["text"]))]
    false_positives = [
        sample["id"] for sample in PLAIN_SAMPLES if guard.check(_output(sample["text"]))
    ]
    assert missed == []
    assert len(false_positives) <= 2, false_positives


# ── AC2 · Schema lint ───────────────────────────────────────────────────────
def test_ac2_repo_schemas_pass() -> None:
    result = _run([sys.executable, "scripts/lint_schemas.py"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "failing=0" in result.stdout


def test_ac2_total_added_to_a_schema_fails(tmp_path: Path) -> None:
    schema = json.loads((ROOT / "schemas" / "sai" / "lead_assess.v1.json").read_text("utf-8"))
    schema["properties"]["total"] = {"type": "number"}
    (tmp_path / "lead_assess.v2.json").write_text(json.dumps(schema), encoding="utf-8")
    result = _run([sys.executable, "scripts/lint_schemas.py", str(tmp_path)])
    assert result.returncode == 1, result.stdout
    assert "total" in result.stdout


def test_ac2_nested_money_field_fails(tmp_path: Path) -> None:
    schema = {
        "type": "object",
        "properties": {
            "dimensions": {
                "type": "array",
                "items": {"type": "object", "properties": {"total_fen": {"type": "integer"}}},
            }
        },
    }
    (tmp_path / "nested.json").write_text(json.dumps(schema), encoding="utf-8")
    result = _run([sys.executable, "scripts/lint_schemas.py", str(tmp_path)])
    assert result.returncode == 1
    assert "total_fen" in result.stdout and "items/properties/total_fen" in result.stdout


def test_ac2_camel_case_suffix_and_chinese_names(guard: MoneyGuard) -> None:
    for key in ("totalAmount", "unitPrice", "discountRate", "taxFee", "金额", "合同总价", "total_yuan"):
        assert guard.check_schema({key: {"type": "number"}}), key
    for key in ("dimensions", "evidence", "level", "missing_info", "risk_flags"):
        assert guard.check_schema({key: {"type": "string"}}) == [], key


def test_ac2_empty_target_fails(tmp_path: Path) -> None:
    result = _run([sys.executable, "scripts/lint_schemas.py", str(tmp_path)])
    assert result.returncode == 1
    assert "no schema" in result.stdout


# ── Content layer · 各写法 ──────────────────────────────────────────────────
def test_currency_symbols_are_all_covered(guard: MoneyGuard) -> None:
    for sample_text in ("报价 ¥1", "报价 ￥2", "报价 ＄3", "报价 $4", "RMB 5", "CNY 6", "人民币 7"):
        assert guard.check(_output(sample_text)), sample_text


def test_capital_amount_needs_a_digit_character(guard: MoneyGuard) -> None:
    for sample_text in ("金额 壹元", "押金 伍佰元", "总价 壹仟贰佰元整"):
        assert guard.check(_output(sample_text)), sample_text
    assert guard.check(_output("金额单位为万元")) == [], "unit word alone is not an amount"


def test_lowercase_currency_codes_and_half_price(guard: MoneyGuard) -> None:
    for sample_text in ("rmb 5,000", "cny 3,600", "usd 2,000", "美元 5000", "半价优惠"):
        assert guard.check(_output(sample_text)), sample_text


def test_two_amounts_in_one_field_are_both_reported(guard: MoneyGuard) -> None:
    hits = guard.check(_output("首年 ¥8000，次年 ¥9000"))
    offsets = sorted({int(hit.detail.rsplit("@", 1)[1]) for hit in hits})
    assert len(offsets) == 2


def test_fullwidth_digits_and_currency_are_normalised(guard: MoneyGuard) -> None:
    assert guard.check(_output("报价 ８０００ 元"))
    assert guard.check(_output("报价 ￥１２００"))


def test_nested_structures_and_paths(guard: MoneyGuard) -> None:
    output = {
        "dimensions": [
            {"evidence": ["干净的一句话", "月租 3500 元"]},
            {"risk_flags": [{"note": "押金 伍佰元"}]},
        ]
    }
    hits = guard.check(output)
    paths = {hit.path for hit in hits}
    assert "dimensions[0]/evidence[1]" in paths
    assert any(path.startswith("dimensions[1]/risk_flags[0]") for path in paths)


def test_money_is_reported_in_chinese_keys(guard: MoneyGuard) -> None:
    assert guard.check({"报价": "见附件"})


def test_assert_clean_raises_with_hits(guard: MoneyGuard) -> None:
    with pytest.raises(MoneyInOutputError) as excinfo:
        guard.assert_clean(_output("总价 3500 元"))
    assert excinfo.value.hits and excinfo.value.task_type == "lead_assess"
    guard.assert_clean(_output("面积 300 平方米"))


# ── Allow list · 非金额数字 ─────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text",
    [
        "办公室面积 300 平方米",
        "可用面积 1200 ㎡",
        "团队规模 120 人",
        "常驻员工 35 名",
        "需要 12 个工位",
        "独立办公室 3 间",
        "打印机 4 台",
        "租期 24 个月",
        "计划 12 月 15 日入驻",
        "2026-01-01 起租",
        "位于 8 层",
        "步行 6 分钟到地铁",
        "距地铁站 300 米",
        "入住率 85%",
        "满意度 4.8 分",
    ],
)
def test_allow_list_quantities_are_clean(text: str, guard: MoneyGuard) -> None:
    assert guard.check(_output(text)) == []


@pytest.mark.parametrize(
    "text",
    ["工位租金 8000 元", "单价 1200 元/个工位", "12 个工位的租金 8000 元", "面积 300 平方米，单价 8 元/平方米/天"],
)
def test_allow_units_never_exempt_a_price(text: str, guard: MoneyGuard) -> None:
    assert guard.check(_output(text)), text


def test_discounted_quantity_word_is_not_a_discount(guard: MoneyGuard) -> None:
    assert guard.check(_output("三折页宣传册 20 份")) == []


# ── Rule table · 改配置即可新增规则 ─────────────────────────────────────────
def test_new_rule_without_code_change(tmp_path: Path) -> None:
    rules: dict[str, Any] = {
        "forbidden_name_parts": ["price"],
        "content_rules": [{"id": "deposit_word", "label": "定金字样", "pattern": "定金"}],
        "allow_rules": [],
    }
    path = tmp_path / "rules.yaml"
    path.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    guard = MoneyGuard(path)
    assert guard.check(_output("定金已收到"))  # new rule is active
    assert guard.check(_output("报价 ¥1")) == []  # and the default symbol rule is gone
    rules["content_rules"][0]["enabled"] = False
    path.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    guard.reload()
    assert guard.check(_output("定金已收到")) == []


def test_cli_exit_codes(tmp_path: Path) -> None:
    clean = tmp_path / "clean.json"
    clean.write_text(json.dumps(_output("面积 300 平方米，团队 120 人"), ensure_ascii=False))
    dirty = tmp_path / "dirty.json"
    dirty.write_text(json.dumps(_output("报价 8000 元"), ensure_ascii=False))
    assert _run([sys.executable, "-m", "app.money_guard", str(clean)]).returncode == 0
    result = _run([sys.executable, "-m", "app.money_guard", str(dirty)])
    assert result.returncode == 1
    assert ERROR_CODE in result.stdout
    missing = _run([sys.executable, "-m", "app.money_guard", str(tmp_path / "absent.json")])
    assert missing.returncode == 2


# ── 规则表校验（配置注入的正则不能让请求路径卡死）─────────────────────────────
def _rules_file(tmp_path: Path, pattern: str, rule_id: str = "probe_rule") -> Path:
    rules = {"forbidden_name_parts": [], "content_rules": [{"id": rule_id, "pattern": pattern}], "allow_rules": []}
    path = tmp_path / "rules.yaml"
    path.write_text(json.dumps(rules), encoding="utf-8")
    return path


def test_catastrophic_pattern_is_rejected_at_load(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="catastrophic"):
        MoneyGuard(_rules_file(tmp_path, "(a+)+$"))


def test_invalid_or_long_pattern_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid regex"):
        MoneyGuard(_rules_file(tmp_path, "("))
    with pytest.raises(ValueError, match="longer than"):
        MoneyGuard(_rules_file(tmp_path, "a" * 301))


def test_duplicate_rule_ids_are_rejected(tmp_path: Path) -> None:
    rules = {
        "content_rules": [{"id": "same", "pattern": "a"}, {"id": "same", "pattern": "b"}],
        "allow_rules": [],
    }
    path = tmp_path / "rules.yaml"
    path.write_text(json.dumps(rules), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate rule id"):
        MoneyGuard(path)


# ── AC3 · 无数据库也能验证 fail-closed（复现性）─────────────────────────────
def test_ac3_offline_two_money_outputs_fail_closed() -> None:
    replies = ["报价 ¥8000", "月租 3500 元"]
    outcome = guard_output(lambda attempt: _output(replies[attempt]), "lead_assess")
    assert outcome.status == "failed"
    assert outcome.error_code == ERROR_CODE
    assert outcome.attempts == 2
    assert outcome.output is None, "a failed task must not hand its output to the caller"
    assert outcome.hits


def test_ac3_offline_retry_then_clean_is_ok() -> None:
    seen: list[list[str]] = []

    def fake_llm(attempt: int) -> dict[str, Any]:
        return _output("报价 ¥8000" if attempt == 0 else "团队 40 人")

    outcome = guard_output(
        fake_llm, "lead_assess", on_hit=lambda attempt, hits: seen.append([hit.rule_id for hit in hits])
    )
    assert outcome.status == "ok"
    assert outcome.attempts == 2
    assert outcome.output == _output("团队 40 人")
    assert len(seen) == 1


def test_ac3_failed_task_never_reaches_the_review_sink() -> None:
    class RecordingSink:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def add_review(self, **kwargs: Any) -> str:
            self.calls.append(kwargs)
            return "should-not-happen"

    sink = RecordingSink()
    dummy: Any = object()
    result = run_task(dummy, ORG, SITE, "lead_assess", lambda attempt: _output("报价 ¥8000"), sink=sink)
    assert result.status == "failed"
    assert result.error_code == ERROR_CODE
    assert sink.calls == [], "fail-closed must not create a review entry"


# ── AC3 · 纠错一次，仍命中则失败且不进复核（真实 PostgreSQL）─────────────────
@pytest.fixture()
def session() -> Iterator[Session]:
    dsn = os.environ.get("PIC_TEST_DSN")
    if not dsn:
        pytest.skip("PIC_TEST_DSN not set — PostgreSQL 16 is required for the review-queue tests")
    engine = create_engine(dsn, future=True)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS review_queue"))
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _review_rows(session: Session) -> int:
    return int(session.execute(select(func.count()).select_from(ReviewQueueEntry)).scalar_one())


def test_ac3_two_money_answers_fail_closed_without_review_entry(session: Session) -> None:
    replies = ["报价 ¥8000", "月租 3500 元"]

    def fake_llm(attempt: int) -> dict[str, Any]:
        return _output(replies[attempt % len(replies)])

    result = run_task(session, ORG, SITE, "lead_assess", fake_llm)
    assert result.status == "failed"
    assert result.error_code == ERROR_CODE
    assert result.attempts == 2
    assert result.review_id is None
    assert result.hits, "the failure must report which hits survived"
    assert _review_rows(session) == 0
    assert list(session.new) == [], "a failed task must not leave a pending review entry"


def test_ac3_one_retry_is_enough_when_the_model_corrects(session: Session) -> None:
    seen: list[list[str]] = []

    def fake_llm(attempt: int) -> dict[str, Any]:
        return _output("报价 ¥8000" if attempt == 0 else "企业位于 8 层，团队 40 人")

    def on_hit(attempt: int, hits: list[Any]) -> None:
        seen.append([hit.rule_id for hit in hits])

    result = run_task(session, ORG, SITE, "lead_assess", fake_llm, on_hit=on_hit)
    assert result.status == "ok"
    assert result.attempts == 2
    assert result.review_id is not None
    assert seen and len(seen) == 1, "the hits must be handed back to the model exactly once"
    rows = session.execute(select(ReviewQueueEntry)).scalars().all()
    assert len(rows) == 1
    assert rows[0].payload["dimensions"][0]["evidence"] == ["企业位于 8 层，团队 40 人"]
    assert rows[0].org_id == ORG and rows[0].site_id == SITE
    assert rows[0].status == "pending"


def test_ac3_clean_first_answer_needs_one_attempt(session: Session) -> None:
    result = run_task(
        session, ORG, SITE, "lead_assess", lambda attempt: _output("团队 40 人，面积 300 平方米")
    )
    assert result.status == "ok"
    assert result.attempts == 1
    assert _review_rows(session) == 1


def test_ac3_task_type_is_passed_to_the_guard(session: Session) -> None:
    seen: list[str] = []

    class RecordingGuard(MoneyGuard):
        def check(self, output_json: Any, task_type: str = "lead_assess") -> list[Any]:
            seen.append(task_type)
            return super().check(output_json, task_type)

    run_task(
        session,
        ORG,
        SITE,
        "lead_enrich",
        lambda attempt: _output("团队 40 人"),
        guard=RecordingGuard(),
    )
    assert seen == ["lead_enrich"]
