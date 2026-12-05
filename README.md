# Olist 电商供应链数仓与自进化智能问数平台 (Olist Data Agent)

基于 **DuckDB + dbt Core + sqlglot + FastMCP + Streamlit** 构建的端到端现代数据栈与自进化智能问数（Text-to-SQL & Variance Attribution）平台。

## 核心能力

1. **防膨胀电商与商户授信数仓 (`dbt_project/` + `data/warehouse/olist_dw.duckdb`)**
   - 贴源导入 11 张 Olist 交易与招商漏斗原始表（含 `raw_orders` 99,441 行、`raw_order_items` 112,650 行、`raw_geolocation` 1,000,163 行等），时间轴等距平移至 `2026-11-30`。
   - 构建 `staging` -> `intermediate` -> `marts` 共 **22 个 dbt 模型**，通过 **83 项 dbt 质量断言**（0 失败）。
   - 修复 `customer_id -> customer_unique_id` 复购归因（核验复购客户 2,997 人，复购率 **3.12%**），并通过 `int_order_payments_agg` 预聚合消除支付多对多扇出膨胀（支付总额 16,008,872.12 核对相对偏差 `1.95e-14`）。

2. **通用数仓 MCP 协议与安全守卫 (`mcp_server/`)**
   - `server.py`: 基于 FastMCP 暴露 6 个标准工具（`search_metrics`、`get_schema_and_joins`、`execute_safe_query`、`analyze_lineage_impact`、`get_quality_report`、`run_attribution`）。
   - `guardrails.py`: 基于 `sqlglot` AST 拦截非 `SELECT/WITH` 写操作、自动注入 `LIMIT` 上限（默认 500）、阻断未预聚合的多对多粒度冲突连表。
   - `profiler.py` & `metrics_store.py`: 支持任意 DuckDB 冷启动结构探测、在线自定义指标（经 `sqlglot` + DuckDB `EXPLAIN` 校验后实时注册血缘）。
   - `evolution_store.py`: 版本化自进化记忆（术语别名、表避坑经验、高分 Few-Shot），支持单条一键回滚。

3. **智能体编排与多维异动归因 (`agent/`)**
   - `disambiguator.py`: 多口径歧义主动反问（如 GMV 下单/支付/签收口径、商户备货延误率 vs 物流配送延误率）。
   - `attribution.py`: 通用累加型（Delta 贡献）与比率型（Bennet/Shapley 率效应 + 结构占比偏移）多维异动归因引擎。
   - `client.py`: 统一编排离线规则演示模式与 OpenAI/DeepSeek/DashScope 兼容接口。

4. **五视图双分组 BI-First 平台 (`web/app.py` + `web/data_access.py`)**
   - **分析工作台**：
     - **经营指标驾驶舱（默认首页）**：自动探测数仓最新完整账期，渲染 6 张带 12 个月迷你趋势折线的核心北极星 KPI 卡，支持业务域筛选与“一键归因 / 追问 AI”直达。
     - **智能问数与多维归因**：中文官方认证指标归因、动态账期下拉、SQL 与自愈轨迹查看、Plotly 多维归因图、一键转入测试题库。
   - **数据治理与评测台**：
     - **血缘拓扑与质量巡检**：原生 Mermaid 分层血缘图谱（`raw -> staging -> intermediate -> marts -> metric`）与 dbt 质量巡检看板。
     - **指标治理与冷启动探测**：14 个认证指标与探测草稿/归档池隔离管理、在线自定义指标、冷启动新库探测、自进化记忆回滚。
     - **活体评测与测试题库**：三轮评测对比看板与测试题库 CRUD 管理台。
   - **并发与安全**：只读 DuckDB 主连接配合线程局部 `cursor()` 与分层缓存；严格遵守本地 `.env` 密钥零网页暴露红线。

## 快速启动

```bash
# 1. 安装依赖（跨平台，推荐使用 uv）
uv sync

# 2. 首次克隆后拉取公开数据集并构建本地 DuckDB 三层数仓
uv run python scripts/download_olist.py
uv run dbt build --project-dir dbt_project --profiles-dir dbt_project
uv run python scripts/extract_lineage.py

# 3. 启动 Streamlit 平台
uv run streamlit run web/app.py
```

如需切换真实大模型，可参考 `.env.example` 复制创建本地 `.env`（已被 `.gitignore` 忽略，绝不上传密钥），在其中配置 `COMMAND_CODE_API_KEY`（默认接口 `https://api.commandcode.ai/provider/v1`）或 `OPENAI_API_KEY`、`DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY`。为保障安全，密钥仅在服务端从本地 `.env` 或环境变量读取，绝不在网页端展示或输入；可在网页左侧边栏点击“打开 / 刷新在线模型列表”下拉切换模型并自动保存为默认模型。未配置密钥时默认以**离线规则演示模式**运行，所有查询仍真实执行于本地 DuckDB 数仓。

## 运行测试

```bash
uv run pytest -p no:cacheprovider tests/ -q
```
