# 当前状态

更新：2026-12-06 16:40:00 +08:00

## 当前目标

- 目标：已完成 `web/app.py` 模块化瘦身（2,748 → 1,861 行，拆分 `web/charts.py` 与 `web/decomposition_tree.py` 并清理死代码，111 项全量测试零回归），并沉淀下一阶段架构对标与工程路线图 `docs/ARCHITECTURE_BENCHMARKS_AND_ROADMAP.md`（冻结前端打磨，聚焦 P0-1 真实 LLM 消融评测、P0-2 AI 主动治理闭环、P0-3 自进化防污染门禁与 P0-4 云端迁移文档）。
- 范围：涵盖 `mcp_server/drilldown.py`、`agent/attribution.py`、`mcp_server/evolution_store.py`、`web/data_access.py`、`web/copilot_prompts.py`、`web/charts.py`、`web/decomposition_tree.py`、`web/app.py`、`docs/ARCHITECTURE_BENCHMARKS_AND_ROADMAP.md`、`.streamlit/config.toml`、`pyproject.toml` 及全量测试；严格遵守本地 `.env` 密钥零网页暴露与私有目录 `.gitignore` 隔离红线。
- 验收条件：`uv run pytest -p no:cacheprovider tests/ -q` 111 项全部通过（12.22s）；`git status` 确认无密钥、无大文件、无忽略目录误入跟踪。
- 阶段：Phase 1–3、前端终版与模块化瘦身已验收，即将提交推送至 `origin/main` 并启动 Milestone 1（P0-1 真实 LLM 消融评测与 5 道防死循环熔断）。
- 下一步：推送阶段基线至 `origin/main` → 执行 Milestone 1（扩充黄金评测集、升级 `scripts/run_eval.py` 接入真实 DeepSeek API 与 5 道防死循环硬熔断、先跑 `--limit 5` 冒烟验证）。

## 已确认事实

| 模块或事项 | 当前状态 | 证据路径/检查方式 | 核验时间 |
|---|---|---|---|
| 01 巴西电商与授信三层数仓（0101–0105） | 已完成 | `dbt_project/`、`data/warehouse/olist_dw.duckdb`、`lineage.json`、`quality_report.json`；22 models + 83 tests 全绿，复购率 3.12%，支付偏差 1.95e-14 | 2026-12-05 08:15:02 +08:00 |
| 02 数仓 MCP 插件与治理能力（0201–0205） | 已完成 | `mcp_server/server.py`、`guardrails.py`、`profiler.py`、`metrics_store.py`、`retry_engine.py`；注册 10 核心指标，19 项单测通过 | 2026-12-05 08:17:45 +08:00 |
| 03 智能体、归因与自进化（0301–0305） | 已完成 | `agent/client.py`、`disambiguator.py`、`attribution.py`、`mcp_server/evolution_store.py`；7 项智能体测试通过 | 2026-12-05 08:19:19 +08:00 |
| 04 活体评测题库与对比框架（0401–0405） | 已完成（确定性基线） | `eval/seed_questions.json`（50 题实跑核验）、`eval/question_bank.py`、`scripts/run_eval.py`、`eval/reports/three_round_comparison.json`；59 项测试通过 | 2026-12-05 10:32:23 +08:00 |
| 05 网页交互台与项目说明（0501–0504 + Phase 1–3 + 顶部胶囊导航与因果驾驶舱） | 已完成 | `web/app.py`、`web/data_access.py`、`web/copilot_prompts.py`、`mcp_server/drilldown.py`、`agent/attribution.py`、`mcp_server/evolution_store.py`、`.streamlit/config.toml`、`README.md`；顶部 4 入口胶囊导航、68%/32% 双栏驾驶舱、零闪烁 SVG Power BI 分解树弹窗、原生 Light/Dark 适配与去黑话净化，111 项全量测试通过 | 2026-12-06 13:25:00 +08:00 |
| 密钥防泄露与在线模型选择 | 已完成 | `agent/client.py`、`tests/test_secret_safety.py`；网页端零密钥输入，支持在线拉取 111 个模型并持久化默认模型 | 2026-12-05 11:11:17 +08:00 |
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
| P1 | 执行 Phase 2 重构（主动异动雷达、sqlglot 零幻觉快捷下钻与口径透明徽章、三层交互指标树、局部刷新隔离） | Phase 1 已验收（`df58fe5`） | `pytest` 104 passed 且 `AppTest` 端到端通过 | 已完成 |
| P2 | 实跑真实大模型三轮对比评测 | 本地 `.env` 已配置可用密钥 | `eval/reports/three_round_comparison.json` 中 `live_llm_evaluated` 为 `true` | 待启动 |
| P3 | 执行 Phase 3 重构（右侧滑出副驾、LMDI/Adtributor 归因升级、自进化反哺推荐提问） | Phase 2 完成 | `pytest` 109 passed（含 LMDI 守恒残差 < 1e-6、Adtributor 排序与抽屉端到端通过） | 已完成 |

## Skill 匹配记录

| 任务/范围 | 检查时间 | 已有技能与匹配结论 | 公开检索状态/来源 | 采用或不采用的理由 |
|---|---|---|---|---|
| 历史数据与开源基准调研 | 2026-12-05 08:00:00 +08:00 | `agent-reach`（CLI 未安装），改用内置 `search_web` | 已通过公开检索核实 GitHub/Kaggle/HuggingFace 真实链接 | `agent-reach` 命令在本机不可用，按规则改用可用网页检索能力 |
| 需求澄清与项目迁移初始化 | 2026-12-05 08:45:00 +08:00 | `grill-me`、`find-skills`（随模板常驻） | 已有适用无需外查 | 遵守模板常驻规则，按用户确认的目录树与分工落地 |
| GitHub 仓库初始化与上传 | 2026-12-05 10:00:00 +08:00 | 宿主无 git/GitHub 上传专用技能；`orca-cli` 的 worktree 能力与本任务不匹配；`find-skills`、`grill-me` 已常驻加载 | 未外查：本机 `git 2.54.0` + `gh 2.96.0` 直接满足需求 | 用现有 CLI 执行，不引入新依赖或第三方技能 |
| Phase 2 BI-First 与 AST 下钻重构 | 2026-12-05 21:55:00 +08:00 | 宿主无 Streamlit/sqlglot 专用技能；`find-skills`、`grill-me` 已重新加载常驻 | 未外查：已有 Streamlit 1.68.0 原生 `@st.fragment`/badge 与 `sqlglot` AST 完整满足需求 | 原位复用既有依赖，零新增第三方包或外部技能 |

## 探索与协作检查点

- 两次 `gh` 设备码授权均由用户完成，各一次尝试即通过，无受阻分支。

## 阻塞、假设与未验证事项

- 已修复 `pyproject.toml` 缺 `pythonpath = ["."]` 的问题，目前 `uv run pytest -p no:cacheprovider tests/ -q` 可直接跑通 109 passed（16.99s）。
- 本地 `.env` 按硬红线不读取、不回显；此前交接快照注明已配置 `COMMAND_CODE_API_KEY`（默认模型 `claude-opus-5-5`），但真实大模型三轮评测（`run_eval.py --three-round`）尚未实跑，当前 `eval/reports/` 仍为离线确定性模式产物。
- Phase 2 + Phase 3 改动目前在本地工作区已通过 109 项单测与 `AppTest` 端到端测试，尚未执行 `git commit` / `git push`（遵守硬红线第 6 条，待用户确认后执行），且尚未在真实桌面浏览器 8501 端口人工视觉复核。

## 恢复点

- 当前停在：Phase 1–3 与前端统一交互骨架终版走查修复全部完成，111 项自动化测试全绿（13.08s），核心文档与交接快照已同步。
- 最近有效产物：`mcp_server/drilldown.py`、`agent/attribution.py`、`mcp_server/evolution_store.py`、`web/data_access.py`、`web/copilot_prompts.py`、`web/app.py`、`.streamlit/config.toml`、`tests/test_dual_pane_copilot_cockpit.py`
- 回滚依据：GitHub 远程仓库 `main` 分支（`85dd0a7`）与本地 `.git`。
- 恢复动作：在仓库根目录运行 `uv run pytest -p no:cacheprovider tests/ -q`，预期 111 passed。
- 相关避坑：`PIT-001`、`PIT-002`、`PIT-003`、`PIT-004`、`PIT-005`
