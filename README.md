# poc-2540 · 招商 AI「AI 不算钱」金额字样拦截器（S5-SAI-008）

会员空间平台 · Stage v AI 辅助工具 · 招商 AI。落实「金额一律由程序按价格规则表计算，AI 不算钱」在 **AI 输出侧**的拦截：

- **Schema 层**：招商 AI 输出 Schema 里不允许出现金额字段名（`price`/`amount`/`total`/`discount`/`fee`/`cost` …，以及 `_fen`/`_yuan` 结尾），`scripts/lint_schemas.py` 扫 `schemas/sai/*.json`，命中即退出码 1。
- **内容层**：扫描输出中所有字符串字段——货币符号（¥ ￥ ＄ $ RMB CNY 人民币）、数字紧邻「元/块/万元」、`N 折`、百分比折扣、中文大写/中文数字金额——命中即 `MONEY_IN_OUTPUT`。
- **允许名单**：面积（平方米/㎡）、人数（人/名）、工位数（个/工位/间/套/台）、月数、日期、楼层、时长、距离、评分等非金额数字不拦截；按「数字+单位」识别，不用上下文关键词。
- **纠错一次**：命中后由模型调用层带命中项重试一次；仍命中 → 任务 `failed`、`error_code=MONEY_IN_OUTPUT`，**不生成复核条目、不展示给用户**。
- **规则表在配置里**：`config/money_rules.yaml`，新增/停用规则无需改代码（`MoneyGuard.reload()` 即时生效）。

## 目录

```
app/money_guard.py          MoneyGuard：check(output_json, task_type) / check_schema / assert_clean + CLI
app/pipeline.py             run_task：模型调用 → 拦截 → 纠错一次 → failed 或写 review_queue
config/money_rules.yaml     ① Schema 禁用字段 ② 内容层正则 ③ 允许名单 ④ 任务类型
schemas/sai/*.json          招商 AI 输出 Schema（lead_assess / lead_enrich）
scripts/lint_schemas.py     Schema lint（退出码 1 = 有金额字段）
data/money_samples.json     120 条虚构正反样例（60 金额 / 60 非金额，逐条标注预期命中规则）
tests/test_money_guard.py   验收测试（含真实 PostgreSQL 16 的复核队列断言）
docs/test-results.txt       本机实测原始输出
.github/workflows/ci.yml    GitHub Actions：3.11/3.12 + PostgreSQL 16 服务容器
```

## 运行与测试

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

# Schema lint：0 = 通过
python scripts/lint_schemas.py

# 单条输出：干净退出 0，含金额退出 1 并打印命中
python -m app.money_guard output.json --task lead_assess

# 全量验收（需要一个 PostgreSQL 16；CI 用服务容器提供）
export PIC_TEST_DSN='postgresql+psycopg://postgres:postgres@127.0.0.1:5432/qa_2540'
ruff check app tests scripts && mypy app tests scripts && pytest -q
```

没有现成数据库时可以二选一：

```bash
docker run -d --name pg16 -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16
export PIC_TEST_DSN='postgresql+psycopg://postgres:postgres@127.0.0.1:5432/qa_2540'

# 或者用自带脚本（PG_BIN 指向任意 PostgreSQL 16 的 bin，进程内自建集群，TCP + SCRAM）
PG_BIN=/path/to/postgresql/16/bin sh scripts/test.sh
```

`scripts/test.sh` 在没有 `PIC_TEST_DSN` 也没有 `PG_BIN` 时仍会跑 ruff/mypy/pytest，但 4 个复核队列用例会 **skip 而不是假通过**。

## 规则表

### ① Schema 层（`forbidden_name_parts` / `forbidden_suffixes`）

英文按「词」匹配：下划线、连字符、camelCase 都会拆开，`unitPrice`、`unit_price`、`unit-price`、`totalAmount` 全部命中。中文按包含匹配：`合同金额`、`报价说明`、`费用` 都算金额字段。`_fen`/`_yuan`/`_cents`/`_rmb` 后缀兜底。默认词表：

| 类别 | 词 |
| --- | --- |
| 英文 | price, amount, total, subtotal, discount, fee, cost, budget, revenue, salary, deposit, money, currency, tax, commission, rebate |
| 后缀 | `_fen`, `_yuan`, `_cents`, `_rmb` |
| 中文 | 报价, 金额, 总价, 单价, 折扣, 费用, 成本, 预算, 押金, 租金, 佣金, 返点 |

`schemas/sai/lead_assess.v1.json`、`lead_enrich.v1.json` 是当前两个输出 Schema，均无金额字段；给任意一个加 `total`（哪怕是 `items.properties.total_fen` 这种嵌套）`lint_schemas.py` 即退出 1 并打印 JSON 路径。

### ② 内容层（`content_rules`）

| id | 拦截 |
| --- | --- |
| `currency_symbol` | ¥ ￥ ＄ $ / RMB CNY USD（大小写均可）/ 人民币 美元 美金 港币 港元 欧元 |
| `amount_unit` | 8000 元 / 3500 块 / 2.5 万元 / 12,000.00 元 / 300 元/月 |
| `discount_zhe` | 8 折 / 8.5 折 / 打 850 折（「三折页/折叠」不算） |
| `discount_percent` | 优惠 20% / 20% 折扣 / 15% off |
| `capital_amount` | 壹仟贰佰元整 / 伍佰元 / 叁万元 / 捌拾万元整 |
| `chinese_numeral_amount` | 一万元 / 两千元 / 三万五千元 / 十块（「一块」按数量处理） |
| `discount_chinese` | 打八折 / 享九折 |
| `half_price` | 半价 / 半价优惠 |

每条规则有 `id`、`label`、`pattern`、可选 `enabled`。新增一条（例如「定金」）只加一段 YAML，代码不动——`tests/test_money_guard.py::test_new_rule_without_code_change` 用临时规则表验证了这一点。

### ③ 允许名单（`allow_rules`）

| id | 允许的数字 |
| --- | --- |
| `area` | 300 平方米 / 88 平米 / 1200 ㎡ / 45 平方 |
| `headcount` | 120 人 / 35 名 |
| `seats` | 12 个工位 / 3 间 / 4 台 / 6 套 / 4 部 |
| `months` | 24 个月 / 2 个月 |
| `date` | 12 月 15 日 / 2026-01-01 / 2026/03/01 / 14:30 |
| `floor` | 8 层 / 12 楼 / B1 层 |
| `duration` | 6 分钟 / 8 小时 / 5 个工作日 / 30 天 |
| `distance` | 300 米 / 25 公里 / 800 m |
| `percent_plain` | 入住率 85%（后面不跟 off/优惠/折扣/折） |
| `score` | 4.8 分 |

允许名单按 **单位** 匹配，刻意不用「工位/面积」这类上下文关键词：`工位租金 8000 元`、`单价 1200 元/个工位`、`12 个工位的租金 8000 元` 全部仍然拦截（回归测试见 `test_allow_units_never_exempt_a_price`）。这是本模块最容易做错的地方——按上下文豁免会把「工位租金」这类真实价格放过。

## 拦截流程

```
模型输出 ──► MoneyGuard.check(output, task_type)
                ├─ 干净 ──► review_queue 写 1 条（org_id/site_id/task_type/payload）→ status=ok
                └─ 命中 ──► 把命中项回传模型，重试 1 次
                              ├─ 干净 ──► 写 1 条复核 → status=ok, attempts=2
                              └─ 仍命中 ─► status=failed, error_code=MONEY_IN_OUTPUT,
                                          attempts=2, review_id=None，输出不返回给调用方
```

`run_task` 的 `on_hit` 回调把第一次的命中项交给模型调用层拼纠错提示；失败时 `session.new` 为空，数据库里没有任何复核行（`test_ac3_two_money_answers_fail_closed_without_review_entry` 断言行数 0）。

复核队列表遵循一期统一约定：

```sql
CREATE TABLE review_queue (
  id uuid PRIMARY KEY,
  org_id uuid NOT NULL,
  site_id uuid NOT NULL,
  task_type varchar(40) NOT NULL,
  status varchar(16) NOT NULL DEFAULT 'pending',
  payload jsonb NOT NULL,
  created_by uuid NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  deleted_at timestamptz NULL   -- 软删除
);
```

## 验收标准 → 测试

| AC | 内容 | 测试 |
| --- | --- | --- |
| 1 | 120 条中 60 条金额全部命中，60 条非金额误报 ≤ 2 | `test_ac1_sample[M001…N060]`（120 个参数化用例，金额样例逐条断言预期规则）、`test_ac1_dataset_shape_and_budget` |
| 2 | 任一 Schema 加 `total` 时 lint 退出码非零 | `test_ac2_total_added_to_a_schema_fails`、`test_ac2_nested_money_field_fails`、`test_ac2_repo_schemas_pass`、`test_ac2_camel_case_suffix_and_chinese_names` |
| 3 | FakeLLM 连续两次含「¥」→ failed / MONEY_IN_OUTPUT / 无复核条目 | `test_ac3_offline_two_money_outputs_fail_closed`（无数据库即可复现）、`test_ac3_failed_task_never_reaches_the_review_sink`、`test_ac3_two_money_answers_fail_closed_without_review_entry`（真实 PostgreSQL 行数断言） |

另有内容层各写法、全角归一、嵌套路径、允许名单、规则热加载、CLI 退出码、纠错一次成功、task_type 透传等用例；总 166 例。

## 实测结果

见 `docs/test-results.txt`：PostgreSQL 16.4（TCP + SCRAM-SHA-256）上 ruff `All checks passed!`、mypy `Success: no issues found`、pytest 全绿；GitHub Actions（3.11/3.12 双矩阵 + `postgres:16` 服务容器）在该 commit 上全部 success。

## 安全与健壮性

- 规则表由运维在启动时以文件路径注入（`MoneyGuard(rules_path)`），不接受用户上传或请求体输入；正则只在构造/`reload()` 时编译一次。
- 加载时校验：规则 id 非空且不重复、pattern 长度 ≤ 300、正则语法合法，并对 `(a+)+$` 这类灾难性回溯做 4 组对抗输入的探测（单次 > 0.25s 即拒绝启动），避免 ReDoS 进入请求路径。
- 扫描只做本地字符串正则，无网络、无磁盘 IO；命中即失败关闭，不把带金额的文本写日志或返回前端。

## 集成点与边界

- 模型调用层在解析完 JSON、写入复核队列/返回前端之前调用 `guard.check(output, task_type)`；命中即触发纠错重试，失败不落库、不出前端。
- 依赖：PyYAML、SQLAlchemy 2、psycopg 3；无第三方境外 SDK，无外部网络调用，金额不进入 AI 输出（因此也没有「分/元」换算问题）。
- 全部数据为虚构测试数据，不含客户名称、真实企业或个人信息；本单信息仅用于完成本单。
- 依赖其他工单（价格规则表、任务编排）时，本模块只依赖 `config/money_rules.yaml` 与 `task_type`，无需等待上游接口，可按桩先行。
