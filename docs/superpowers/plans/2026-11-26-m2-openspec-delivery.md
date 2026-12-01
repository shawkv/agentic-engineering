# M2 · OpenSpec 需求交付技术方案与开发计划

**交付目标**　用「列表空态新增重试按钮」跑通 OpenSpec 规格、人工审批、候选补丁、独立 CI 复验和人工评审包。同一条流水线应能证明为什么正确变更可以送审，以及为什么其它候选被阻断。

**实施基线**　M1.1 和 M1.2 已随 `774ab9d` 合入 `main`，基线全量测试 54 项通过。M2 复用候选 Git 树、实际 Diff、执行事件和执行门禁。

**实施边界**　OpenSpec 是唯一规格入口。Python 核心复用现有 `Spec`、`ApprovalStore`、`RestrictedExecutor` 和 `GateDecision`。M2 首先验证本地可复现的 CI 交接。人工评审包是本阶段的交付终点，团队身份、托管 CI 与合并授权沿现有路线图接入。

## 技术方案

```text
OpenSpec 变更 + 可信验收清单 + 代码基线
  → 冻结规格版本，人工审批
  → 对候选补丁签发一次性授权
  → 受限执行器生成 Git 树与实际 Diff
  → 从已验证的树生成候选提交
  → 独立 runner 对基线与候选提交复验
  → 交付门禁核验证据并输出人工评审包或阻断原因
```

### 1. 固定 OpenSpec 输入及审批对象

试点固定 `@fission-ai/openspec@2.2.0`，真实 CLI 验收使用临时目录中的安装。官方包要求 Node.js `>=22.20.0`。适配器调用预配置的准确版本，运行目录是从指定规格源提交导出的独立快照。CLI 运行超时、退出码异常、JSON 结构不符或校验结果无效时中止导入。 [官方版本](https://github.com/Fission-AI/OpenSpec/releases/tag/v2.2.0) · [版本与 Node.js 约束](https://github.com/Fission-AI/OpenSpec/blob/v2.2.0/package.json) · [CLI 文档](https://github.com/Fission-AI/OpenSpec/blob/v2.2.0/docs/cli.md#validation-commands)

```sh
openspec validate add-list-retry --type change --strict --json --no-interactive
openspec show add-list-retry --type change --json --deltas-only --no-interactive
```

- 用 `show` JSON 的 `id`、`title` 和结构化 `deltas` 填充 `Spec`。从 `requirement.name` 和 `scenarios[].name / rawText` 保留验收场景及原文。对 CLI 根目录、变更 ID、基础规格、增量规格及相关配置建立可核对的来源清单。首批处理 `ADDED`、`MODIFIED`，遇到其它操作时返回明确的导入阻断。 [上游输出实现](https://github.com/Fission-AI/OpenSpec/blob/v2.2.0/src/commands/change.ts#L146-L170) · [场景解析实现](https://github.com/Fission-AI/OpenSpec/blob/v2.2.0/src/core/parsers/markdown-parser.ts#L143-L175)
- 可信清单显式给出稳定的 `case_id`、场景定位及受控测试入口。定位包含能力路径、需求名和场景名。新增行为和既有回归都要能映射到有效测试，缺失、重复或歧义在审批前报出。首例使用 `retry-on-empty` 和 `populated-list-regression` 两个验收标识。
- 将规格来源、代码基线提交、精确路径白名单、验收映射、测试计划摘要和门禁策略版本组成一份不可变快照。将快照和带摘要的规格版本写入同一 SQLite 事务，由现有审批存储确认该版本。重跑同一导入请求复用该版本。快照内容变化时创建新版本，旧审批、授权及 CI 证据继续可查。

### 2. 生成与验证实际候选提交

- 可信工作流从已审批快照读取基线和路径，绑定授权。编码入口提交补丁字节，不传入修改范围或审批人。规格过期、补丁摘要不符和实际 Diff 越界按 M1.2 规则阻断。
- 在隔离候选库复验 Git 树和实际 Diff 摘要，再用 `git commit-tree` 把已验证的树写成候选提交，指定批准的基线为唯一父提交。作者、时间和提交消息取自持久化的执行输入，确保同一运行重试可得到同一提交。保存前回读候选提交的父提交、树和 Diff，并关联运行、规格版本以及执行记录。 [Git `commit-tree` 文档](https://git-scm.com/docs/git-commit-tree)
- 以同一执行记录为幂等键。若进程退出时提交对象或独立引用已存在，恢复时校验既有结果并登记。记录与引用不符则暂停。后续版本变化使候选留在历史，当前版本必须重新完成审批和验证。

### 3. 独立验证与交付门禁

- 可信 runner 为每个用例按基线或候选提交建立独立检出。试点由固定摘要的 harness 运行可信合成用例，其子进程使用精简环境。每次运行记录实际测试标识、退出码和输出标记。候选补丁只能修改样例应用允许的路径。
- 基线应确认重试新增用例因预期断言失败，且有数据列表回归通过。候选应同时通过新增行为和有数据列表回归。超时、启动失败、用例未收集、跳过或被取消统一记为 `unverified`，并保留诊断日志。运行完成但断言失败记为 `failed`。
- 每项证据携带规格版本与快照摘要、代码提交、稳定验收标识和实际测试标识、runner 运行标识与起始时间、测试计划和原始报告摘要。门禁对照已审批测试映射，并从报告核对回执结论。相同回执重复送达时复用原记录。重试保留历史，生效顺序取可信 runner 的启动时间。
- 交付门禁根据当前获批快照和已登记候选计算 `GO` / `NO_GO`。发送评审包前，在同一事务中复核当前版本、候选引用、实际 Diff 和来源基线。候选按已登记授权的签发顺序生效。评审包包含快照、审批、补丁与 Diff 摘要、候选提交、逐条证据、决定和原因。放行含义是进入人工评审，合并由独立授权流程处理。

## 实施任务

以下路径是本轮拟定的文件边界，按先红后绿逐批交付。

| 批次 | 拟改动 | 独立验收 |
| --- | --- | --- |
| 1. OpenSpec 契约与样例 | `tests/fixtures/openspec/list-retry/`、`tests/integration/test_openspec_contract.py`、`src/agentic_engineering/adapters/openspec.py` | 用真实 2.2.0 CLI 生成通过样例和失败样例，验收场景字段能反查原文。版本错误、重复场景和不支持的变更类型产生明确阻断。 |
| 2. 冻结规格与审批范围 | `src/agentic_engineering/core/feature.py`、`src/agentic_engineering/runtime/feature.py`、`tests/unit/core/test_feature_workflow.py` | 相同输入恢复到同一规格版本。改变范围、测试绑定、来源内容或基线时生成新版本。重启后可恢复审批对象。按需为审批存储补一个读取当前版本的接口。 |
| 3. 候选提交交接 | 扩展 `runtime/execution.py` 的候选产物读取接口，候选登记留在 `runtime/feature.py` | 正确补丁的提交父节点等于基线且树等于执行记录。越界、树改变、源基线变化或规格失效时阻断。引用已生成但数据库写入中断时可重试恢复。 |
| 4. 独立 CI 复验 | `src/agentic_engineering/adapters/ci.py`、样例仓库与可信测试 harness、`tests/integration/test_feature_delivery.py` | 对实际基线和候选分别跑测试。证据拒收用例覆盖旧提交、遗漏、超时、退出结果与记录不符。 |
| 5. 门禁与评审包 | `core/feature.py`、`runtime/feature.py`、`tests/integration/test_feature_delivery.py`，验收后更新 README | 五种主验收通过。旧审批和旧证据可审计。重复回执和重启不中断追溯。每次阻断给出缺失证据、失效版本或具体文件路径。 |

**开工用例**　先写 `test_openspec_import_maps_required_scenarios`。用真实 OpenSpec 样例验证 `retry-on-empty` 和 `populated-list-regression` 都映射到可跑的验收项，再写缺映射的拒绝用例。随后才实现导入适配器。

## 端到端验收矩阵

| 场景 | 预期决定 | 可核对产物 |
| --- | --- | --- |
| 新增重试通过，有数据列表回归通过，Diff 在范围内 | `GO`，生成评审包 | 相同候选提交下两条通过证据，基线红测及原始报告摘要 |
| 有数据列表回归结果缺失 | `NO_GO`，补跑指定用例 | 缺失的 `populated-list-regression` 标识 |
| 补丁触碰批准范围外的文件 | `NO_GO`，回到修改范围或重新审批 | 越界路径与执行门禁记录 |
| 审批后提交新版规格 | `NO_GO`，新版等待审批 | 新旧版本引用、旧审批和失效原因 |
| CI 结果属于旧候选提交 | `NO_GO`，复验当前提交 | 当前与回执中的两个提交标识 |

**恢复复验**　规格版本已写入但快照写入失败时，事务回滚两笔写入，重启后可重新冻结为首个版本。候选引用写入后、候选登记前中断时，重新验证并登记原提交。CI 超时后重新运行可补齐证据。CI 结果入库与规格修订并发时，旧结果继续可查，由当前审批门禁阻断旧版本。相同 CI 回执重复到达时复用原记录，同一次运行的结果相互冲突时阻断。

**交付门槛**　真实上游 CLI 契约测试、五种端到端验收、故障恢复用例和全量质量检查全部通过后，更新 README、NoteTool 和 `.agent/state.json`。记录每阶段耗时、重试次数和各阻断原因，测试日志仅使用合成样例。后续 M3 沿用证据和评审包协议接入缺陷修复，M4 增加 CLI 与评估，M5 接入企业身份和托管 CI。

## 试点验收记录

- 在 Python 3.11 和 3.13 上使用真实 OpenSpec 2.2.0 跑全量测试，两个环境均通过 91 项。Ruff lint、改动文件格式、mypy、wheel 构建与架构 SVG 解析通过。
- 五项交付验收通过。正确补丁生成可送审的评审包。没有有数据列表回执时报告缺失用例。越界时指出 `unrelated.txt`。规格修订后要求新审批。真实旧候选提交的回执被拒收并指出新旧提交。
- 规格事务回滚、候选登记重试、CI 超时重试和回执与审批并发均通过。补充验证覆盖测试错绑、报告结果不一致、实际 Diff 损坏、未改动的 Git 对象缺失及延迟回执。
- Python 3.13 全量耗时 25.05 秒。真实 CLI 接入到评审用例 1.48 秒，旧候选阻断用例 1.16 秒，候选登记恢复 0.72 秒，含 CI 重试与并发校验的用例 1.44 秒。候选登记恢复和 CI 复验各验证一次有效重试。

```sh
# AGENTIC_OPENSPEC 指向 OpenSpec 2.2.0 的可执行文件
AGENTIC_OPENSPEC="$openspec_cli" uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked mypy src
```
