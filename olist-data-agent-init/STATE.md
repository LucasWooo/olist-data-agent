# 当前状态

更新：2026-12-05 10:33:00 +08:00

## 当前目标

- 目标：完成仓库脱敏清理、跨平台相对路径改造与历史重写，并保持 GitHub 远程仓库（`https://github.com/LucasWooo/olist-data-agent`）与本地一致。剩余唯一实质缺口是真实大模型三轮评测，等待用户填入 `COMMAND_CODE_API_KEY`。
- 范围：移出与工程无关的个人文档、修复 `mcp_server/config.py` 与 `scripts/run_eval.py` 跨平台相对路径、清理记录文档中的本机绝对路径与 Windows 专属命令、重跑 93 项全量测试并重建干净单提交 `main` 推送至远端。
- 验收条件：远程 `refs/heads/main` = 本地 HEAD；CI run success；`git ls-files` 无 `.env`、无密钥、无 `.duckdb`、无原始 CSV、无本机绝对路径或个人备注；`uv run pytest -p no:cacheprovider tests/ -q` 93 项全通过。
- 阶段：GitHub 干净基线已就绪，待真实模型评测
- 下一步：用户本地 `.env` 填入 `COMMAND_CODE_API_KEY` 后执行 `uv run python scripts/run_eval.py --three-round`。

## 已确认事实

| 模块或事项 | 当前状态 | 证据路径/检查方式 | 核验时间 |
|---|---|---|---|
| 01 巴西电商与授信三层数仓（0101–0105） | 已完成 | `dbt_project/`、`data/warehouse/olist_dw.duckdb`、`lineage.json`、`quality_report.json`；22 models + 83 tests 全绿，复购率 3.12%，支付偏差 1.95e-14 | 2026-12-05 08:15:02 +08:00 |
| 02 数仓 MCP 插件与治理能力（0201–0205） | 已完成 | `mcp_server/server.py`、`guardrails.py`、`profiler.py`、`metrics_store.py`、`retry_engine.py`；注册 10 核心指标，19 项单测通过 | 2026-12-05 08:17:45 +08:00 |
| 03 智能体、归因与自进化（0301–0305） | 已完成 | `agent/client.py`、`disambiguator.py`、`attribution.py`、`mcp_server/evolution_store.py`；7 项智能体测试通过 | 2026-12-05 08:19:19 +08:00 |
| 04 活体评测题库与对比框架（0401–0405） | 已完成（确定性基线） | `eval/seed_questions.json`（50 题实跑核验）、`eval/question_bank.py`、`scripts/run_eval.py`、`eval/reports/three_round_comparison.json`；59 项测试通过 | 2026-12-05 10:32:23 +08:00 |
| 05 网页交互台与项目说明（0501–0504） | 已完成（本地就绪） | `web/app.py`、`web/offline_demo.py`、`README.md`；HTTP 200 探活与 `AppTest` 通过 | 2026-12-05 08:24:19 +08:00 |
| 跨平台路径与脱敏改造 | 已完成 | `mcp_server/config.py` 锚定项目根目录、`scripts/run_eval.py` 改写相对路径输出、移除本机绝对路径与个人文档 | 2026-12-05 10:33:00 +08:00 |
| GitHub 仓库初始化与上传 | 已完成 | `https://github.com/LucasWooo/olist-data-agent`（PUBLIC，默认 `main`） | 2026-12-05 10:07:55 +08:00 |

## 环境与运行

| 项目 | 当前值 | 核验状态 |
|---|---|---|
| 项目根目录/工作目录 | 仓库根目录（跨平台相对路径解析） | 2026-12-05 10:33:00 +08:00 已核验 |
| 运行环境与版本 | Python 3.12（`uv` 托管 `.venv`）、`uv`、`git`、`gh` | 2026-12-05 09:59:00 +08:00 已核验 |
| GitHub 授权与提交身份 | `gh` 登录 `LucasWooo`（keyring 存储）；token scopes `gist`、`read:org`、`repo`、`workflow`；本地 `user.name=LucasWooo` | 2026-12-05 10:07:20 +08:00 已核验 |
| 启动/验收入口 | 见 `olist-data-agent-init/AGENTS.md` 核心入口；`uv run pytest -p no:cacheprovider tests/ -q` | 2026-12-05 10:33:00 +08:00 |
| 后台任务或调度 | 无常驻后台调度 | 2026-12-05 10:09:30 +08:00 已核验 |

## 待办

| 优先级 | 可执行动作 | 前置条件/触发条件 | 验收条件 | 状态 |
|---|---|---|---|---|
| P1 | 配置大模型 API Key 并跑通真实三轮对比评测与网页真模型对话 | 用户在 `.env` 填入可用密钥（当前 `COMMAND_CODE_API_KEY` 为空） | `eval/reports/three_round_comparison.json` 中 `live_llm_evaluated` 为 `true` 且结果零退化 | 待启动 |
| P2 | GitHub 公开仓库与 `main` 推送 | 用户已确认仓库名与公开可见性 | 远程 `main`、CI 绿、`olist-data-agent-init/` 在列 | 已完成（2026-12-05 10:07:55 +08:00） |
| P3（可选） | 部署公网 Streamlit 演示链接 | 用户指定托管平台与账号 | 公网链接可正常访问 | 待启动 |

## Skill 匹配记录

| 任务/范围 | 检查时间 | 已有技能与匹配结论 | 公开检索状态/来源 | 采用或不采用的理由 |
|---|---|---|---|---|
| 历史数据与开源基准调研 | 2026-12-05 08:00:00 +08:00 | `agent-reach`（CLI 未安装），改用内置 `search_web` | 已通过公开检索核实 GitHub/Kaggle/HuggingFace 真实链接 | `agent-reach` 命令在本机不可用，按规则改用可用网页检索能力 |
| 需求澄清与项目迁移初始化 | 2026-12-05 08:45:00 +08:00 | `grill-me`、`find-skills`（随模板常驻） | 已有适用无需外查 | 遵守模板常驻规则，按用户确认的目录树与分工落地 |
| GitHub 仓库初始化与上传 | 2026-12-05 10:00:00 +08:00 | 宿主无 git/GitHub 上传专用技能；`orca-cli` 的 worktree 能力与本任务不匹配；`find-skills`、`grill-me` 已常驻加载 | 未外查：本机 `git 2.54.0` + `gh 2.96.0` 直接满足需求 | 用现有 CLI 执行，不引入新依赖或第三方技能 |

## 探索与协作检查点

- 两次 `gh` 设备码授权均由用户完成，各一次尝试即通过，无受阻分支。

## 阻塞、假设与未验证事项

- `.env` 中仅 `COMMAND_CODE_BASE_URL`、`COMMAND_CODE_MODEL` 有值，`COMMAND_CODE_API_KEY` 为空，因此真实大模型三轮评测未运行，评测报告仍为离线确定性模式，未伪造任何真模型得分。
- `eval/reports/latest_report.md` 与 `three_round_comparison.json` 已切换为相对路径并重新生成，不再包含任何本机绝对路径。
- 未安装 `playwright`，网页端仅通过 Streamlit 端口 HTTP 200 探活与 `AppTest` 渲染测试，未在真实桌面浏览器人工截屏复核。

## 恢复点

- 当前停在：已完成脱敏清理、跨平台路径改造与历史重写，工作区无未提交变更。
- 最近有效产物：`data/warehouse/olist_dw.duckdb`、`web/app.py`、`eval/seed_questions.json`、`https://github.com/LucasWooo/olist-data-agent`
- 回滚依据：GitHub 远程仓库 `main` 分支与本地 `.git`。
- 恢复动作：在仓库根目录运行 `uv run pytest -p no:cacheprovider tests/ -q`，预期 93 passed。
- 相关避坑：`PIT-001`、`PIT-002`、`PIT-003`、`PIT-004`、`PIT-005`
