# Agentic Engineering Platform

[English](README.md) · 简体中文

**一个正在开发的 AI 编程框架：让 AI 写代码，但不让它给自己的改动放行。** 研发定义业务行为、验收标准和可接受的风险；编码智能体提出改动；框架的目标是根据实际测试结果和明确的人工授权，决定这次改动能否进入下一步。

**当前分支已实现：**需求规格、产物、证据和门禁决定的[类型模型](src/agentic_engineering/core/models.py)、[规格与证据 JSON Schema](schemas/)，以及重启后恢复最新门禁决定的 [SQLite 账本](src/agentic_engineering/runtime/ledger.py)。[审批存储](src/agentic_engineering/runtime/approval.py)可恢复待审批规格，并为获批版本和补丁摘要签发一次性授权。[受限执行器](src/agentic_engineering/runtime/execution.py)将获准补丁应用到隔离的 Git 索引，生成候选树和实际 Diff，并支持中断恢复和[离线回放](src/agentic_engineering/core/execution.py)。

## 方法从哪里来

这个平台把作者在 `agent-hub` 中积累的需求交付和缺陷修复经验，提炼成可复用的企业级 AI 编程标准。`story-gate` 提供了从需求原文提取条款、确认功能点基线的做法。`bugfix-gate` 提供了核验根因、审计实际 Diff、验证既有行为的做法。

在此基础上，平台借鉴 OpenSpec 的规格变更思路和 Superpowers 的开发实践。研发用 Spec 明确预期行为、验收场景和修改边界。AI 根据批准的基线拆解计划，通过测试驱动开发实现变更，再将实际改动和回归结果交给研发评审。交付质量取决于已确认的需求能否逐条得到验证。

例如，研发批准了列表空态的展示规则，随后需求又增加了重试按钮。M2 将新增交互及验收场景冻结为新版规格，要求重新确认开发范围。旧批准仍可追溯到原版规格。

## 为什么需要门禁

假设 AI 为列表页加了空状态。空列表测试通过了，但缺少**列表有数据时**的回归结果。需求流程会暂停送审并指出缺失的用例。

| 规划中的流程 | 研发需要定义 | 评审者应该拿到 |
| --- | --- | --- |
| 需求开发 | 用户可观察的行为、验收场景、允许修改的范围 | 每条需求对应的实际改动和验证结果 |
| 缺陷修复 | 原始现象、预期行为、不能受影响的旧路径 | 根因证据、原问题验证和回归结果 |

设计上，模型可以提建议，但建议本身不是写权限。一次审批应只对特定改动生效。后续计划提供离线回放，让贡献者无需账号或密钥，也能检查一次放行为什么成立、另一次为什么被拒绝。

## 总体架构

下图展示目标架构。**OpenSpec 是唯一的规格入口**，负责增量规格、验收场景和实施任务。Agentic Engineering 编排需求与缺陷工作流，在人工确认规格版本与范围后，由编码 Agent 在沙箱内用 TDD 生成候选补丁。

受限执行器核对规格版本、补丁摘要、基线提交和允许修改的路径。M2 试点在隔离仓库生成候选提交，由本地 runner 分别检出基线和候选提交，执行验收及回归用例。交付门禁核对实际证据后决定能否进入人工评审。项目专属工具通过适配器接入公开核心。

![企业级编码交付架构，包含 OpenSpec、审批、TDD、CI 门禁和已实现的底座](docs/diagrams/architecture.zh-CN.svg)

## 开发任务如何流转（规划中）

![从任务到评审](docs/diagrams/workflow.zh-CN.svg)

## 开发路线与验收条件

| 里程碑 | 怎样才算完成 |
| --- | --- |
| M1.1 · 人工审批与恢复 **（已实现）** | 重启后仍能恢复待审批的规格版本。给空态新增重试按钮后，新版规格须重新确认。补丁授权绑定版本和摘要，只能消费一次。 |
| M1.2 · 权限与离线回放 **（已实现）** | 执行器拦截未授权的补丁，在中断后检查候选结果，相同事件可以离线重算门禁决定。 |
| M2 · 需求开发工作流 **（试点已实现）** | 正确补丁进入评审。缺回归结果、实际 Diff 越界、审批版本失效和旧候选提交证据均触发阻断。 |
| M3 · 缺陷修复工作流 **（下一步）** | 证明修复前原路径失败、修复后通过、正常对照场景通过。根因和复验证据进入评审包。 |
| M4 · CLI 与评估 | 新贡献者可运行、检查、恢复并回放放行和拒绝案例；评估报告提供误判与人工介入的原始计数。 |
| M5 · 私有扩展验证 | 通过公开接口接入知识库和工具，不修改通用核心，不暴露私有产物。 |

## 现在可以试什么

在仓库根目录执行，环境要求 Python 3.11+、`uv` 和 Git：

```sh
uv sync --locked --extra dev
uv run pytest -q
```

这些测试覆盖[规格审批与并发授权消费](tests/unit/core/test_approval.py)，以及[补丁范围、中断恢复与离线回放](tests/unit/core/test_execution.py)。可信调用方通过 `bind_grant` 绑定基线和路径范围。`execute` 接收授权 ID 与补丁字节，将候选 Git 树及 `candidate.diff` 保存到独立目录。企业身份系统通过后续适配器接入。参与开发请看[贡献指南](CONTRIBUTING.md)和[公开与私有内容边界](docs/architecture/public-private-boundary.md)。

完整试点需要 Node.js 22.20.0 或更新版本。将 OpenSpec 安装到临时目录并复跑真实 CLI 契约和交付用例。

```sh
openspec_tools="$(mktemp -d)"
npm install --prefix "$openspec_tools" --ignore-scripts @fission-ai/openspec@2.2.0
AGENTIC_OPENSPEC="$openspec_tools/node_modules/.bin/openspec" \
  uv run --locked pytest -q tests/integration/test_openspec_contract.py tests/integration/test_feature_delivery.py
```

可信调用方将 `OpenSpecImporter.load()` 的结果转为快照，通过 `FeatureWorkflow` 冻结、授权和生成候选提交。独立 runner 的回执包含规格版本、准确提交、用例和报告摘要。试点 runner 只用于可信合成样例，托管 CI、执行沙箱和团队身份属于后续集成。 [端到端示例](tests/integration/test_feature_delivery.py) · [M2 实施方案](docs/superpowers/plans/2026-11-26-m2-openspec-delivery.md) · [贡献者复跑指南](docs/m2-contributor-replay.md)

[安全政策](SECURITY.md) · [MIT 许可证](LICENSE)
