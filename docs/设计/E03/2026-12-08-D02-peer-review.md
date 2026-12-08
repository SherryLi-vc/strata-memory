# E03 D02 与 guarded probe 返修：独立同行设计预审

- 审查日期：2026-12-08（Asia/Shanghai）。
- 审核角色：独立同行子代理 `/root/e11_design_review`；本次仅为同行预审，**不是指定 E11 工程师的正式增量签核**，不关闭 E11-D02、不批准候选提升。
- 被审仓库：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E03/strata-memory-dev`，分支 `engineer/e03`。
- 前序 HEAD：`f8fbb12540d930ab08d7e6fd35b9a93ff7fcc6ce`。
- 被审文档：`docs/设计/E03/2026-12-08-D02与probe返修.md`。
- 被审文件 SHA256：`79bf315ab76bfad0a68202abe6b9aa6b767f6e98ab5b7a3739b301314a4d0fa8`。
- 精确设计提交 SHA：`207b9b6e8d93ad652bec7f758ddaa140d613dd53`。先完成提交前文件预审，再核对该提交中的 Git blob SHA256 与上述指纹一致；本报告绑定该设计提交，后续设计内容变化需审相应增量。

## 结论

**同行预审通过，无设计必改项，可以提交该设计。** 在用户本轮明确返修范围与 E00 调度下，仅实施 E03 自有工具/测试；正式 D02 签核、契约冻结和实际集成安装仍分别等待 E11/E00。当前没有正式组合候选，不得按单独 dry-run 修复 SHA 或旧 wheel 声称正式安装复测完成。

## 固定输入与实际核查

| 来源 | 精确版本及路径 |
|---|---|
| 原设计 | E03 clone `docs/设计/E03/install-compatibility.md` @ `3ca2bb56b57b0659d0023c08d73c101ca87e9a0c` |
| 现行制度 | 主仓 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2` |
| OpenRouter 增量 | `docs/规划/2026-12-08-OpenRouter-JEV接入与预算变更.md` @ `f6e7fc071ed6ae74c4a28d241ae98244f0794c63` |
| 指定 E11 首轮 | E11 clone `docs/审查/E11/首轮设计审查.md` @ `03659f173e0d9ac25bdd68907ba40316dbc6988c`，E11-D02 |
| E00 原反馈 | E00 clone `docs/集成/E00/20261208-02-intake/E03-反馈.md` @ `ad5fc486885eff8ef8dd52adc7233554205852bd` |
| E00 最新派单 | **主仓** `docs/集成/E00/20261208-04-formal-and-d04/E03-返修与安装复测.md` @ `d2a3c47125f72948522f727d5685354a4c5a8f3c` |
| dry-run 代码认可边界 | E11 clone `docs/审查/E11/20261208-03-dryrun/正式审核.md` @ `9672cad77eb5012279a9c889febce79d139852d1` |

主仓为 `/Users/vizhangkk/Desktop/strata memory/strata-memory-dev`；角色 clone 为同工作区 `parallel-development/E00/strata-memory-dev` 与 `parallel-development/E11/strata-memory-dev`。最新派单仓外 FEEDBACK 指向主仓，上述对象可从主仓读取，不能因 E00 clone 未包含该对象便当作其不存在。

实际读取当前 E03 `probe.py`、`run.py` 及产品 migration 入口。现有 probe 仅无 guard 时提前退出；hash 条件没有前置，dependency 失败被收集后仍可能继续构造 LocalEmbeddingProvider。设计针对这一真实缺口，将 hash/provider/runtime/依赖/安装来源检查提前，失败退出2且不创建 palace、不导入产品或模型；runner 将非零聚合为 fail，未降低阈值。现有 runner 缺逐命令完整时间/依赖构建环境/源码稳定指纹，设计的证据字段增量与 E00 新派单相符。未运行测试、未修改实现、未读取凭据或执行付费调用。

## 逐项审查结果

1. OR01–OR04 覆盖无key启动、显式decision缺凭据、关闭不读key/不初始化、不出站、预算耗尽规则/Null、base/Lite无新增云强依赖。无key启用与disabled/exhausted零secret读取的差异明确，不会用“缺key”遮蔽预算先决判断。
2. 只定义语义观察点，没有发明 DTO、配置字段、公开错误码或冻结接口ID。E05/E06/E07 所需 contract_id 与各SHA保持 null/blocked，待正式冻结后逐字段映射及复审；fake transport明确仅边界验证，不算生产或云端验收。
3. 原十项与新增四项分母版本化，历史证据不改；I06真语义/native无出站独立blocked，hash与Python guard不会代替它。
4. guarded probe负例包含实际guard+缺hash、错误hash、非local、显式hash但runtime存在、必要依赖不满足；用dist-info/哨兵而非安装模型。断言先决失败没有产品/模型副作用，符合停止而非仅记录失败的要求。
5. dry-run CLI 新断言在旧产品上预期失败，既不降低标准也不擅改 migrate_v02.py。正式候选必须同时有 E00 dry-run 修复和 E03 返修，并由 E00 下发完整SHA；旧wheel仅诊断。
6. 命令完整日志/退出码、UTC及上海起止、依赖/解释器/wheel/源码指纹与tracked符号链接处理都有设计。运行前后变化判fail，历史失败保留，新READY后写，不把未来SHA写入证据。

## 实施检查提示（不阻断设计）

- `find_spec` 使用顶层模块名；不要为了检查可发现性而导入 runtime。发行版名按 `-`/`_` 归一化，模块名按 Python 实际名称对应，尤其 sentence-transformers/sentence_transformers。
- CLI migrate 的 stdout 包含JSON之后的 dry-run提示，解析要确认真实JSON字段并保留完整原输出；不要仅匹配字符串。所有快照只针对自有合成目录，不能把报告输出本身写进被要求完全不变的目录。
- 追加字段应不破坏既有report消费者；启动失败也记录命令及错误，不能漏行后将后续阶段当pass。stdout/stderr日志指纹绑定最终关闭后的内容。
- 正式候选未下发前交回工具定向证据与旧wheel诊断失败即可，独立列出正式集成安装blocked和OR契约blocked，不宣称E03或D02已整体关闭。
