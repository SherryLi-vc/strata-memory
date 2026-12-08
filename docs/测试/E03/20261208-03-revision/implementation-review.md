# E03 返修实现整体同行审查

- 日期：2026-12-08（Asia/Shanghai）。
- 审核角色：独立同行子代理 `/root/e11_design_review`；不是指定 E11 正式签核，不关闭 D02，不批准候选提升。
- 仓库：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E03/strata-memory-dev`，分支 engineer/e03。
- 基础范围：`f8fbb12540d930ab08d7e6fd35b9a93ff7fcc6ce`。
- 固定设计：`207b9b6e8d93ad652bec7f758ddaa140d613dd53`，`docs/设计/E03/2026-12-08-D02与probe返修.md`。
- 固定受审实现：`5263114bb37f1c36b89b5a48b0470435f6f2a8ab`。
- 读取该提交相对基础范围的 probe.py、run.py、test_install_contracts.py diff及完整相关函数；没有修改代码、提交或启动产品测试。
- 为避免污染作者正在进行的 clean 源码验证，本报告先写仓外 `../revision-runs/implementation-review.md`，由作者在运行结束后移入 `docs/测试/E03/20261208-03-revision/implementation-review.md`。

## 结论

**needs_changes：两项证据可靠性必改项。** hash/runtime 先决控制的本轮修复方向正确，未发现新的模型初始化或出站路径阻断；但异常源码变化可能丢失总报告，预期 dry-run 失败还丢失子进程原始输出。应补反例、修复并以最终固定SHA验证，保留此原始审查对象及失败证据。

本结论不是正式 E11 审核，也不是实际集成候选安装通过。OR01–OR04、I06 与尚未下发的正式组合候选维持原 blocked 边界。

## E03-RV-01：源码文件消失/类型变化不能可靠记录失败（重要）

位置：`scripts/accept_install/run.py:source_snapshot` 及 `main` 最后的 `after = source_snapshot()`。

快照按 Git index 的 mode 判定 symlink：index 为普通文件、工作树文件已换成symlink时仍调用 `read_bytes()`，跟随目标，违反设计“符号链接按链接文本hash，不跟随”。若 tracked 文件被删除、普通文件换成目录、索引symlink换成普通文件，`read_bytes/readlink` 可抛异常。结束快照在总 try/except 外，因此运行期间出现这些源码变更会直接异常退出，之前命令结果也不会写入 report.json，无法满足“有变化判fail并留完整证据”。开始快照异常同样没有结构化报告。

要求：按实际 lstat/readlink 获取文件类型而非信任 index mode；保留index模式供比较，但对缺失/特殊类型/不可读取对象记录稳定状态或固定错误，不能跟随目标。快照失败须进入结构化fail并最终写出之前的命令证据。增加普通tracked文件替换为目录symlink及文件删除负例，断言不读取链接目标、结果fail且report保留。只测试“原本就是Git symlink”不足以覆盖。

## E03-RV-02：dry-run 突变失败丢失子进程原始证据（重要）

位置：`scripts/accept_install/probe.py:dry_run_cli` 与 `check`。

新CLI探针在 subprocess 返回后，先检查返回码/JSON/前后快照，最后才返回含 stdout、stderr、input_fingerprint 的 detail。旧产品预期路径是CLI退出0、JSON正常但写库；此时 `assert before == after` 抛出只含 E03_DRY_RUN_MUTATED 的异常，`check` 只存异常字符串。子进程的完整 stdout/stderr、退出码、输入/输出快照未进入 JSON 或日志，probe 本身也不打印它们。结果能判fail，却无法按 E00要求交回完整失败命令证据。JSON字段不符合时也只保留stdout而丢stderr。

要求：在任何判据抛错前持久化子命令argv/退出码、完整stdout/stderr及前后快照；检查失败仍将这些字段写入结果/日志，并让证据manifest能指纹核验。新增“退出0、输出合法JSON且修改合成目录”的反例，确认错误判fail同时能复核完整子命令输出，不能靠错误摘要替代原始日志。

## 其余检查

- guard前置之后依次检查显式hash、local provider、禁止runtime存在、必要依赖与wheel来源；失败在palace创建和产品导入之前。runtime用metadata与顶层find_spec检测，无导入语义runtime；构造LocalEmbeddingProvider显式model=hashing，正常路径也规范hash环境。
- 缺hash/semantic值、非local、dist-info/runtime模块、remote版本的子进程反例检查palace/产品/runtime副作用及网络事件；不是仅检查最终返回。
- CLI dry-run使用实际安装入口，固定合成Markdown，核对dry_run/imported/errors与全树文件内容/mtime、无SQLite；没有降低旧产品的失败阈值。上述R2只要求补齐失败证据，不改变判据。
- command新增UTC/上海起止、耗时、退出码、timeout、日志hash和解释器hash，启动失败可记录127；base/remote/build freeze均采集。既有failed优先blocked聚合保持。
- 未引入Router/Decision DTO、真实key读取或付费调用；没有将当前旧产品/旧wheel或单独dry-run修复提交冒充正式E00组合候选。

## 闭合方式

由作者在一次修复批中分别给出上述反例红→绿证据、定向回归和固定源码结果，在交回中区分原审查SHA与修复SHA。无需回改本报告为“已审未来代码”。正式安装仍等E00候选；当前允许的旧wheel诊断应如实保留dry-run失败，补齐原始子命令日志后再归档。
