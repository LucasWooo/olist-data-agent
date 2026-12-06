# Olist 电商供应链数仓与自进化智能问数平台 (Olist Data Agent)

基于 **DuckDB + dbt Core + sqlglot + FastMCP + Streamlit** 构建的端到端现代数据栈与自进化智能问数（Text-to-SQL & Variance Attribution）平台。

## 核心能力

1. **防膨胀电商与商户授信数仓 (`dbt_project/` + `data/warehouse/olist_dw.duckdb`)**
   - 贴源导入 11 张 Olist 交易与招商漏斗原始表（含 `raw_orders` 99,441 行、`raw_order_items` 112,650 行、`raw_geolocation` 1,000,163 行等），时间轴等距平移至 `2026-11-30`。
   - 构建 `staging` -> `intermediate` -> `marts` 共 **22 个 dbt 模型**，通过 **83 项 dbt 质量断言**（0 失败）。
   - 修复 `customer_id -> customer_unique_id` 复购归因（核验复购客户 2,997 人，复购率 **3.12%**），并通过 `int_order_payments_agg` 预聚合消除支付多对多扇出膨胀（支付总额 16,008,872.12 核对相对偏差 `1.95e-14`）。

2. **通用数仓 MCP 协议、安全守卫与零幻觉下钻 (`mcp_server/`)**
   - `server.py`: 基于 FastMCP 暴露 6 个标准工具（`search_metrics`、`get_schema_and_joins`、`execute_safe_query`、`analyze_lineage_impact`、`get_quality_report`、`run_attribution`）。
   - `guardrails.py` & `drilldown.py`: 基于 `sqlglot` AST 拦截非 `SELECT/WITH` 写操作、自动注入 `LIMIT` 上限（默认 500）、阻断未预聚合的多对多粒度冲突连表；支持提取口径透明信任徽章元数据，并在后端直接改写简单查询 AST 实现**零大模型、零幻觉快捷下钻**（复杂多层嵌套/窗口函数自动回退大模型）。
   - `profiler.py` & `metrics_store.py`: 支持任意 DuckDB 冷启动结构探测、在线自定义指标（经 `sqlglot` + DuckDB `EXPLAIN` 校验后实时注册血缘）。
   - `evolution_store.py`: 版本化自进化记忆（术语别名、表避坑经验、高分 Few-Shot），支持单条一键回滚，并自动将高分沉淀问答反哺至首屏驾驶舱与副驾推荐追问。

3. **智能体编排与分层异动归因 (`agent/`)**
   - `disambiguator.py`: 多口径歧义主动反问（如 GMV 下单/支付/签收口径、商户备货延误率 vs 物流配送延误率）。
   - `attribution.py`: 两级证据异动归因引擎——**一级证据（算术恒等拆解）**对 `delivered_gmv = 订单量 × 客单价` 等乘法恒等式执行无残差 **LMDI-I 对数分解**（比率型执行 Bennet/Shapley 分子分母守恒拆解）；**二级证据（多维统计关联）**引入 **Adtributor（JSD 意外度 × 解释力 EP）**综合排序，防止大盘体量区域天然霸榜掩盖中小区域剧烈恶化。
   - `client.py`: 统一编排离线规则演示模式与 OpenAI/DeepSeek/DashScope 兼容接口。

4. **顶部胶囊导航 + 老板视角因果驾驶舱与统一副驾 (`web/app.py` + `web/data_access.py` + `web/copilot_prompts.py`)**
   - **顶部全局胶囊导航（无常驻左侧栏）**：彻底隐藏 Streamlit 原生侧边栏释放 20% 横向空间，顶部统一提供 4 个一级视图入口（`经营指标驾驶舱`、`智能问数与归因`、`血缘与质量巡检`、`指标治理与评测`）与右侧 `⚙️ 引擎与参数` 气泡浮层；全站使用原生 CSS 主题变量，完整适配 Streamlit 右上角 `Settings` 的 `System / Light / Dark` 主题切换。
   - **经营指标驾驶舱（68% 动态画布 ⇄ 32% 可折叠右侧智能副驾）**：
     - 顶部提供 `⚙️ 账期与筛选` 气泡、`📄 导出简报` 弹窗与一键收起/唤起右侧副驾开关。
     - **老板视角因果金字塔**：AI 本期经营焦点简报条 → 第一层通栏北极星卡（`实际签收成交额` + `✨ AI 异动归因` / `🌳 指标分解树`）→ 第二层对称双列（增长引擎量×价拆解 vs 履约与风控健康度预警）。
     - **核心 2×2 业务画布**：巴西各州成交额与运费占比双指标组合图（点击州柱子直接联动全盘并向右侧副驾注入州上下文）、交付延迟天数 vs 客户评分断崖双轴图、支付方式与 1–10 期信用卡客单价切换、Agent 图表动态扩展位（支持从右侧对话流一键 `📌 固定到画布`）。
     - **Power BI 风格指标分解树弹窗**：零闪烁静态矢量 SVG 横向三列分解树（暗色/浅色高对比度自适应、内置贡献度进度条、无连线遮挡符号、顶部支持业务领域/目标指标/下钻维度切换与 `💡 AI 自动追踪最大驱动路径`）。
   - **智能问数与多维归因**：`st.popover` 紧凑参数配置、金字塔式三层归因诊断卡片（结论 + 千分位两位小数指标 → 50/50 双列横向条形图：核心驱动拆解 + 主要影响维度排行 → 默认折叠 `ℹ️ 数据口径与算法校验`）、`st.pills` 快捷下钻胶囊与一键沉淀至自进化记忆。
   - **血缘拓扑、指标治理与活体评测**：原生 Mermaid 分层血缘图谱（支持双向穿透高亮）、dbt 质量巡检看板、14 个中文认证指标治理、冷启动新库探测、自进化记忆回滚、三轮评测对比看板与测试题库 CRUD。
   - **性能、并发与安全**：只读 DuckDB 主连接配合线程局部 `cursor()` 与分层缓存，`@st.fragment` 局部刷新隔离；严格遵守本地 `.env` 密钥零网页暴露红线（全量 **111 项自动化测试**覆盖）。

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
