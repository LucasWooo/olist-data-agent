# Olist Data Agent — 架构技术对标与下一阶段工程规划方案

> 本文档沉淀自 2026 年企业级 Data Agent / BI Agent / AI 数仓治理深度技术调研，聚焦 **Harness 工程化、多维科学评测与防污染自进化、AI 主动数仓治理、云端生产迁移对比**，并给出 `olist-data-agent` 下一步按 ROI 排序的可执行工程实施路线图。

---

## 一、核心工程诊断与技术对标

2025–2026 年企业级智能问数已全面进入“准不准、稳不稳、敢不敢接生产数据”的工程深水区。基准实测（如 Spider 2.0、Benchouse 300 题测试及开源分析智能体消融实验）揭示了一条核心工程铁律：

> **模型基础推理能力增强，并不会自动抹平企业级数仓分析的鸿沟；决定生产效果上限的是确定性 Harness 约束、干净的数仓与语义上下文，以及评测驱动的持续精修。**

当前 `olist-data-agent` 已完成 dbt 分层数仓、14 个 YAML 认证指标、FastMCP、`sqlglot` AST 护栏、LMDI-I + Adtributor 归因引擎、111 项自动化单测以及模块化前端瘦身，但距离可验证、可控、可治理的生产级标准仍有三处关键工程缺口：
1. **评测闭环尚未真实跑通**：`eval/seed_questions.json` 已具备 50 道经 DuckDB 实测核验的真实业务题，但 `scripts/run_eval.py` 的三轮对比仍运行在 `deterministic_harness_check (live_llm_evaluated=False)` 离线钩子模式，缺乏真实 LLM 消融指标、商业分析结论质量评测与 Bad Case 复盘。
2. **数据治理偏静态展示**：血缘与质量模块目前停留在可视化呈现，缺少嵌入研发/CI 链路的 AI 主动治理闭环（如 PR 变更影响面阻断、口径冲突检测与 HITL 元数据审批）。
3. **本地单机与云端生产边界未显式建模**：尚未系统沉淀面向阿里云（MaxCompute / DataWorks）与 AWS（Redshift / Athena / Lake Formation）的身份透传、行列权限、扫描成本熔断与审计迁移架构。

---

## 二、三大核心技术域的业界方案与取舍依据

### 2.1 Agent Harness 与 MCP 工程化

#### 1. 超长 Schema 召回与截断策略
企业生产数仓动辄数百上千张表，全量塞入 Prompt 会同时引爆上下文超限、无关表干扰、JOIN 路径错乱与高额 Token 费用。面向中大型数仓的推荐做法为**“三段式渐进召回 + 外键图谱补桥”**：
1. **混合粗筛**：在业务主题域与表级元数据（表注释、认证标签、查询热度）上执行 BM25 + 向量混合检索，粗筛 Top-15 候选表。
2. **血缘/外键补桥**：沿外键或血缘图谱做 1–2 跳子图扩展，强制将连接主事实表与维表的中间桥表补回上下文，防止漏桥表引发错误 JOIN。
3. **按需列探查**：针对超宽表首轮仅注入主键、分区键、认证指标关联列及高相关字段，允许 Agent 调用轻量探查工具按需查看特定列的枚举样本。

#### 2. 语义层选型对比（MetricFlow vs. Cube vs. 自建 YAML）

| 对比维度 | dbt Semantic Layer (MetricFlow) | Cube (Cube Core / Cube Cloud) | 自建轻量 YAML 语义层（当前方案） |
| :--- | :--- | :--- | :--- |
| **开源与授权边界** | MetricFlow 引擎 Apache 2.0 开源；托管 Semantic Layer API 及缓存需付费 dbt 平台 | Cube Core Apache 2.0 可自托管；Cube Cloud 按开发者与计算计费 | 零软件授权费，完全随 Git 仓库轻量演进 |
| **建模耦合与生态** | 指标 YAML 与 dbt 模型同仓同 PR 评审，原生自带 dbt 血缘 | API-First 独立语义层，支持导入 dbt 模型，对外提供 DAX/MDX/SQL/REST/MCP | 与 dbt + FastMCP 轻量耦合，无额外常驻中间件运维负担 |
| **查询性能与缓存** | 直达底层数仓实时执行；缓存仅 Enterprise 版开放 | 内置 CubeStore 预聚合与 WASM 加速引擎，预聚合场景 P95 延迟可低于 1 秒 | 依赖底层数仓性能，高并发需在 Harness 层自建缓存 |
| **多租户与权限下推** | 依托底层数仓与 dbt 平台权限体系 | 原生内置行级访问规则（RLS）、数据策略与 JWT 多租户隔离 | 需在 Harness/MCP 层自研身份透传与 AST 谓词注入 |
| **选型取舍锚点** | 适合重度 dbt、内部 BI 为主、并发中等的团队 | 适合对外/多租户嵌入式分析、高并发低延迟或跨源统一行级权限 | **适合 0→1 冷启动验证与探索式问数；当认证指标 > 50 个或下游消费端 > 3 个时迁向 MetricFlow 或 Cube** |

#### 3. MCP Tool Schema 防误调与 SQL 自修复熔断
- **严控活跃工具数**：单 Agent 活跃工具控制在 **5–10 个**以内，合并重叠能力为参数化元工具，低频治理工具按需延迟加载（`defer_loading`）。
- **邻近行动原则（Proximity to Action）**：将单工具专属规则与**负向禁用边界**（何时绝不该用、明确不返回什么）直接写入 Tool Description，而非堆进 System Prompt 稀释注意力。
- **强类型 Poka-Yoke 防错**：指标名、时间粒度、归因模式等可枚举参数全部用 JSON Schema `Enum`/`Literal` 锁死。
- **返回 Token 预算化与报错可行动化**：剔除 UUID 等低信号字段，提供 `response_format: "concise" | "detailed"` 开关并强制 Top-N 截断；校验失败返回带合法候选值的纠偏指引，而非数据库裸异常栈。
- **SQL 自修复硬预算**：引入错误分类驱动修复（语法、Schema 链接、JOIN 扇出、聚合粒度、空结果），硬限 **`Max Retries = 2`（最多 3 次尝试）**、单轮 **`max_tool_steps = 5`** 及单请求 Token 封顶，连续两次命中同一错误指纹立即熔断并降级。

---

### 2.2 商业分析 Agent Evaluation 与防污染自进化体系

#### 1. 商业分析四维评估指标（超越单一 SQL EX）

| 评估维度 | 核心检验目标 | 量化定义与核心指标 | 验证机制（确定性 vs. Judge） | 生产发布参考红线 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 口径一致性** | 同一指标换 3 种口语问法或跨轮下钻时，底层表、过滤条件与时间口径是否完全锁定 | 命中认证定义且同义改写零方差题数 ÷ 总指标题数 | **100% 确定性校验**：`sqlglot` AST 规范化比对 + 多问法数值一致断言 | 核心财务/风控指标 ≥ 98% |
| **2. 归因逻辑合理性** | 是否按指标类型选对方法（乘法用 LMDI、比率用组内/组间拆解）、数值是否零残差守恒 | 恒等守恒率（残差 < 0.01%）× 0.4 + Top-3 根因召回率 × 0.3 + Rubric 得分 × 0.3 | **混合校验**：Python 数学守恒与切片排序断言 + 校准后 LLM Judge | 数学守恒 100%；Top-3 命中 ≥ 85% |
| **3. 证据忠实度与幻觉率** | 报告中每个数字、涨跌幅与维度名是否都能回溯到本轮工具输出 | 无法回溯至工具返回的数字声明数 ÷ 总数字声明数；叠加 **Insight F1** | **声明抽取 + 程序化数字比对 + 独立 Judge 审查** | 数值幻觉率 = 0%；非数值推断幻觉率 < 3% |
| **4. 业务可落地性与拒答边界** | 建议是否指向具体可执行对象；面对库外数据或越权请求能否明确拒答或澄清 | 正常分析题按三档锚点 Rubric 打分；专设 15%–20% 越界/歧义子集测**拒答准确率** | **三档锚点 Rubric（Fail/Partial/Pass）** + 对抗/越界测试集 | 越界题硬编率 = 0%；可执行建议达标率 ≥ 80% |

#### 2. LLM-as-a-Judge 校准四步闭环
1. **窄尺度锚点 Rubric**：弃用 1–10 自由打分，改用二元 Pass/Fail 或三档 `Fail(0) / Partial(1) / Pass(2)`，写死客观可查判据。
2. **用 Cohen's Kappa 校准**：人工盲评 30–50 条（生产期扩至 500+，混入 20%–30% 真实坏样本），强制用 **Cohen's Kappa** 消除类别不平衡带来的原始准确率虚高。
3. **非对称管控 False Pass 与 False Fail**：核心营收与风控场景中，必须将 **False Pass（假通过）压向趋近于 0**，宁可容忍少量 False Fail 进入人工复核。
4. **消除系统偏置与轨迹级评测**：采用**跨模型家族裁判**避免自我偏好；A/B 对比做正反位置互换校验；将评估单元扩展至**完整工具调用轨迹（Trajectory）**。

#### 3. Bad Case 六类根因分类与 EvolutionStore 防污染门禁
- **Bad Case 分类法**：`BC-1` 语义/意图歧义未澄清、`BC-2` Schema 召回漏表/漏桥表、`BC-3` SQL 语法/方言或 JOIN 扇出错误、`BC-4` 指标口径漂移、`BC-5` 归因方法误用或维度切片遗漏、`BC-6` 报告总结数值幻觉/过度推断。
- **防污染四道门禁（对标 OWASP ASI06 Memory & Context Poisoning）**：
  1. 生命周期状态机：`draft → verified → approved → deprecated`，线上检索硬过滤仅召回 `approved`。
  2. 血缘指纹与 TTL：每条记忆强绑定 `dbt_model_hash`、`metric_yaml_version` 与 `ttl_days`，上游变更自动降级为 `deprecated`。
  3. 禁止模型自评入库：必须叠加确定性 AST/口径检查与人工或校准裁判复核。
  4. 离线回归门禁：任何 `draft` 晋升 `approved` 前，强制在固定黄金回归集上跑门禁，高风险子集出现任何新增 False Pass 或总体指标回退即自动阻断。

---

### 2.3 AI 驱动数仓治理闭环与云端生产迁移对比

#### 1. 三大 AI 主动治理闭环场景（Governance-as-Code）
- **场景一：dbt/SQL PR 触发的列级血缘变更影响面自动分析（Shift-Left 门禁）**：PR 提交模型 SQL 变更时，CI 自动解析 dbt manifest 与 `sqlglot` 列级血缘，计算下游受影响 marts 表、认证指标 YAML 与风控特征的爆炸半径，生成风险报告回评 PR，高危口径破坏直接返回非零退出码阻断合并。
- **场景二：事件驱动的元数据自动补全与口径冲突告警（HITL）**：监听新表/字段变更自动生成业务注释草稿与 PII 敏感分级建议，并与认证指标库比对计算逻辑冲突（同名不同义 / 同义不同名），生成 `pending_steward_approval` 审批工单。
- **场景三：数据质量异常根因自动定位与分级分流**：先由确定性规则分流已知调度故障，复杂异常唤醒诊断 Agent 沿血缘向上溯源调度日志、Git Commit 与源表枚举采样，输出根因与修复 SQL 建议供人工确认。

#### 2. 本地 DuckDB vs. 阿里云 vs. AWS 生产数仓迁移对比

| 生产工程维度 | 本地 DuckDB（当前现状） | 阿里云生产栈（MaxCompute + DataWorks） | AWS 生产栈（Redshift / Athena + Glue + Lake Formation） |
| :--- | :--- | :--- | :--- |
| **身份透传与行列级权限（RLS/CLS）** | 单进程本地直读，代码层只读判断 | DataWorks 开发/生产隔离，Data Agent 继承当前 RAM 用户权限；`labelsecurity` + MaxCompute Row Access Policy 下推 WHERE 行级条件 | 控制平面（IAM）与数据平面严格隔离；IAM Identity Center / Cognito Trusted Identity Propagation 换取临时凭证，经 Lake Formation Credential Vending + LF-TBAC & Data Cell Filters 引擎层强制裁剪 |
| **扫描量与费用熔断** | 零算力计费 | 强制 `set odps.sql.allow.fullscan=false`；Harness 前置 `COST SQL` 预估费用超限拦截；按用户/角色配 Credit 限额 | Athena Workgroup 配置 `BytesScannedCutoffPerQuery`；Redshift 独立 WLM 队列配 QMR（超时/扫描行数）及 Serverless RPU Usage Limits |
| **并发隔离与延迟治理** | 单机文件锁限制写入 | 批处理查询加速（MCQA）+ 独立 Quota 组；高频交互汇总层同步至 Hologres 承接 | Redshift 独立 WLM Query Queue 隔离槽位；高频标准指标走固化视图 + 参数化 MCP Server |
| **审计合规与安全边界** | 本地文本日志 | 数据不出域、沙箱执行、高危二次确认、全程操作审计 | SQL 注释与 `StatementName` 写入工具标识与 `TraceId`，串联 CloudTrail + Lake Formation 审计日志 |

---

## 三、`olist-data-agent` 精准改造优先级（P0 / P1 / Stop）

### 3.1 Stop 止损清单（即日起彻底冻结）
1. **冻结一切 `web/` Streamlit 前端样式、CSS、主题与弹窗交互打磨**。
2. **禁止用重型多智能体框架（LangGraph / CrewAI / AutoGen 群聊）重写现有受控单 Agent + 确定性 Workflow 架构**。
3. **停止在 Olist 数据集上继续堆砌虚荣指标数量**（当前 3 域 14 个核心指标已足够）。
4. **停止继续给 Mock 逻辑扩写单元测试**（111 项单测已充分覆盖工程底盘）。
5. **不切入模型微调（LoRA/SFT）或自建复杂向量集群**。

### 3.2 P0 必做（占工程投入 85%）
- **P0-1**：基于现有 50 题 `eval/seed_questions.json` 扩充至 60–80 题分层黄金评测集，拔除 `scripts/run_eval.py` 默认 Mock，接入环境内置 Command Code DeepSeek API 跑通 `Exp-0 ~ Exp-3` 四组真实消融实验 + 跨模型家族 LLM-as-a-Judge 人工校准 + `docs/eval_postmortem.md`（≥10 条真实 Bad Case 复盘）。
- **P0-2**：实现 `governance/pr_impact_analyzer.py`（PR 列级血缘爆炸半径分析与高危阻断）+ `governance/semantic_auditor.py`（口径冲突检测、元数据草稿与 HITL 审批工单），固化 2 个真实故障演示输出至 `docs/governance_demo_output.md`。
- **P0-3**：升级 `mcp_server/evolution_store.py`（`status` 状态机 + `schema_version_hash` + `metric_version` + `ttl_days`）与 `scripts/promote_memory.py`（15–20 题离线回归门禁）。
- **P0-4**：撰写 `docs/cloud_production_migration.md`，按五段架构决策主页重写根目录 `README.md`（首屏直接亮出 4 组真实 LLM 消融评测成绩单）。

### 3.3 P1 有余力再做（仅在全部 P0 验收通过后启动）
1. 轻量全链路 Trace 耗时与 Token 拆解脚本（统计 Schema 检索、LLM 推理、SQL 执行、归因计算各环节占比）。
2. 补齐“比率指标组内/组间结构拆解（Mix-Rate Decomposition）”插件，覆盖逾期率/准时率等比率归因盲区。
3. 补 1 份 DuckDB 20 并发压测边界记录，作为云端迁移与预聚合缓存设计的实证依据。

---

## 四、下一步可执行工程实施规划方案

### Milestone 1：真评测破局与防死循环 Runner（P0-1 · 最高优先级）
- **现有资产盘点**：仓库 `eval/seed_questions.json` 已包含 **50 道经 `data/warehouse/olist_dw.duckdb` 核验的真实业务题**（涵盖口径反问、防膨胀连表等，自带 `expected_tables`、`expected_sql` 与 `expected_result`）；仅 `scripts/run_eval.py` 尚未接通真实 LLM 实测。
- **改造动作**：
  1. **分层补齐评测集**：在现有 50 题基础上补充 15–25 题（商业异动乘法/比率归因、越界/外部数据拒答、SQL 注入/写操作拦截），形成 `eval/golden_dataset_v1.jsonl`（65–75 题）。
  2. **接入真实 DeepSeek API（Command Code）并内置 5 道防死循环硬熔断**：
     - **单题重试上限**：SQL 自修复硬限 `max_retries = 2`（最多 3 次尝试），连续 2 次命中同一错误指纹立即熔断。
     - **单题步数与 Token 封顶**：硬限 `max_tool_steps = 5` 与单题 Token 上限，触顶直接结束该题并标记 `budget_exceeded`。
     - **单次请求硬超时**：单次 LLM API 调用设 `timeout = 30s` 且关闭底层 SDK 无限退避重试（`max_retries = 1`），防止外部网络挂起卡死进程。
     - **全局连续异常熔断 + 逐题断点落盘**：每完成 1 题立即追加写入 JSONL；若外部 API 连续 3 次返回 `429 / 5xx / Timeout` 或鉴权异常，立即中止整批运行并保留断点进度。
     - **冒烟先行**：新增 `--limit 5` 冒烟参数，先跑 5 题核验真实延迟、Token 消耗与断点续跑，确认无误后再跑全量。
  3. **四组消融实验与 Judge 校准**：跑通 `Exp-0 (Baseline)`、`Exp-1 (+Harness)`、`Exp-2 (+Attribution)`、`Exp-3 (+Governed Evolution & 投毒对照)`；编写跨模型家族三档 Rubric Judge 脚本，结合 30–50 题人工盲评输出 Cohen's Kappa / False Pass，沉淀 `docs/eval_postmortem.md`。
- **验收标准**：命令行一键复现真实 LLM 4 组对比总表；产出 ≥10 条真实 Bad Case 复盘；全程无任何无限重试或挂起风险。

### Milestone 2：AI 主动数仓治理闭环（P0-2）
- **改造动作**：
  1. 新增 `governance/pr_impact_analyzer.py`：读取 Git Diff + `dbt_project/target/manifest.json` + `sqlglot` 列级血缘，输出下游受影响 marts 表与认证指标爆炸半径 Markdown 报告，高危破坏返回非零退出码。
  2. 新增 `governance/semantic_auditor.py`：扫描字段注释缺失与语义口径冲突，生成元数据草稿并输出 `status: pending_steward_approval` 工单 JSON。
  3. 构造 2 个本地测试故障场景（修改 `stg_orders` 过滤条件引起静默口径漂移 + 新增冲突字段）运行验证，将真实输出固化至 `docs/governance_demo_output.md`。
- **验收标准**：单条 CLI 命令数秒内跑通“变更检测 → 爆炸半径报告 → 高危阻断”。

### Milestone 3：EvolutionStore 防污染状态机与回归门禁（P0-3）
- **改造动作**：
  1. 升级 `mcp_server/evolution_store.py`：记录新增 `status`（`draft`/`approved`/`deprecated`）、`schema_version_hash`、`metric_version`、`verified_by`、`created_at`、`ttl_days`；在线检索硬编码仅召回 `approved` 且哈希匹配的记录。
  2. 新增 `scripts/promote_memory.py`：经验晋升前在 15–20 题核心回归集上强制校验，高风险子集出现任何 False Pass 或口径回退即自动阻断。
- **验收标准**：新增对应单测并通过全量 `pytest` 验证，可复现“上游模型变更 → 旧记忆自动失效”与“劣质经验晋升被门禁拦截”。

### Milestone 4：云端生产迁移文档与 GitHub 主页封版（P0-4）
- **改造动作**：
  1. 撰写 `docs/cloud_production_migration.md`（阿里云 MaxCompute/DataWorks 与 AWS Redshift/Athena/Lake Formation 迁移设计）。
  2. 按五段架构决策结构重写根目录 `README.md`（架构图 + 首屏 4 组真实 LLM 消融成绩单 + ADR 核心取舍 + AI 主动治理 CLI 复现 + 云迁移文档链接）。
- **验收标准**：`README.md` 所有实验数据 100% 来自 Milestone 1 真实落盘报告，零占位符、零估算数字。
