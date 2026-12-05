# 三轮对比评测报告

- 模式: `deterministic_harness_check` (live_llm_evaluated=`False`)
- 说明: 未配置真实大模型 API Key，本次使用确定性离线钩子验证三轮评测流水线与零退化门禁；配置 COMMAND_CODE_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY / DASHSCOPE_API_KEY 后可一键重跑真实大模型实测。
- 零退化校验 (Round 2 -> Round 3): **True**

| 轮次 | 表召回率 | 安全拦截命中率 | 一次成功率 | 自愈后最终一致率 |
|---|---:|---:|---:|---:|
| Round 1: 裸跑基准 | 88.67% | 0.00% | 74.00% | 74.00% |
| Round 2: 语义字典+安全守卫 | 100.00% | 100.00% | 86.00% | 96.00% |
| Round 3: 错题自进化后 | 100.00% | 100.00% | 96.00% | 100.00% |
