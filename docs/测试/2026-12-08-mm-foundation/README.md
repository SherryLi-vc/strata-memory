# MM 可选能力基础验证

2026-12-08；设计17752b3，实现6ecbabf，指南5f9de8f（docs/optional-intelligence.md）。先红后绿：模块缺失收集失败；Null伪ready回归1失败后修复；独立审核另发现factory返回Null可被标ready，补失败测试并拒绝Null及其子类后复审通过。

最终17项测试通过，独立审核复跑17项通过。验证四种Null不持有输入/不输出分数、默认关闭不读环境/不建socket/不调用factory、不返回旧缓存、external许可在缓存前、能力及完整模型配置隔离、多线程同配置只构造一次、未知provider/缺配置/异常/非法接口明确安全失败、布尔/类型严格、无隐式fallback。Ruff通过。全量363项通过见相邻safe-recovery/full-suite.log。

这是MM-01第一批基础库，未接入现有Core召回、Config或工具schema，也未调用Embedding/Reranker/JEV/LLM/JEPA。ready只表示构造及可调用接口通过；fake仅用于契约，不是模型结果。

运行时router/deadline/预算/缓存卸载/在途撤权、profile模板、真实provider与GPU或OpenRouter后端仍需后续设计和验证。MM-01/09整体及真实模型专项未标完成。
