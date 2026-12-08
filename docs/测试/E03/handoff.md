# E03 工程师交回（实现与失败证据包）

- task_id / batch_id / kind：E03 / 20261208-02-implementation / implementation。
- 仓库：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E03/strata-memory-dev`；分支：`engineer/e03`；完整 clone，无 shared/alternates。
- 任务书：`fec6c49e8c5622aab75c1220130600be36c62018`。集成协议：`10d79789581a734ec4b5e55292afac7e968d4ef1`。
- 制度：`docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。
- base_sha：`125ea91c624671170fc87e308d307ae5e78c56a2`；最终 head_sha 见本批仓外 READY.json，避免自引用。
- 设计路径：`docs/设计/E03/install-compatibility.md`；设计及独立审核 SHA：`3ca2bb56b57b0659d0023c08d73c101ca87e9a0c`。报告 `docs/设计/E03/design-review.md`，用户授权的独立 `/root/e11_design_review` 审核通过。
- 实现审查：`docs/测试/E03/implementation-review.md` @ `345945585ae48efdf5002f6740830a39a88f65b2`，审核对象 `87969b4d449ed9e8ba5758828a36c49b6c5cc873`，结论 needs_changes，唯一新增必改 R1 已由后续修复及反例测试闭合；不是 E00 集成批准。
- 公共契约：无新契约；只依赖固定产品基线。`required_contracts=[]`。

## 提交顺序

1. `3ca2bb56b57b0659d0023c08d73c101ca87e9a0c`：设计及独立设计审核。
2. `a75b14062a8f784314ae5c561cd8130fa9fdb8c3`：设计交回报告；该批已单独交回。
3. `87969b4d449ed9e8ba5758828a36c49b6c5cc873`：安装探针与迁移契约测试。
4. `9dc4501379194eeab0c997d16f4c0c66faf38b0f`：R1 缺 guard 提前退出修复与测试。
5. `345945585ae48efdf5002f6740830a39a88f65b2`：原始独立实现审查报告；也是最终 tested_sha。
6. 后续仅文档/日志/manifest 证据提交，精确 SHA 及完整顺序见 READY。不会用文档 HEAD 冒充测试 SHA。

## 结果与限制

覆盖 SM-004/007、PC-10 U01/U14/U16 安装兼容证据及 PC-11 输入；不覆盖完整 UAT/Gate B、真实语义模型、全部历史发行版/OS、源库丢失恢复、真实外部宿主。

| ID | 原验收标准 | 本地结果与证据 |
|---|---|---|
| I01 | 基础 wheel 干净安装、无默认模型运行时 | pass：Python 3.11.11/3.12.8 的独立 build/base venv、pip check、仓外导入、metadata |
| I02 | remote extra 独立安装 | pass：两版 remote venv、四项固定版本、入口/导入、pip check |
| I03 | 旧配置兼容 | pass：缺配置 local、旧配置无 embedding 保留 siliconflow、显式 provider/endpoint |
| I04 | CLI/stdio 不破坏 | pass：help/init/doctor（healthy=true）/stats/export、真实 MCP 初始化与13工具列表 |
| I05 | 基础流程断网 | pass：Python guard 自检及子进程入口检查、实际工作零出站事件、384维 hashing；仅此范围 |
| I06 | 本地语义 embedding 实际无文本出站 | blocked：没有提供可验收权重及 native 网络隔离/监控，本次未下载模型；hash 不代替 |
| I07 | 合成旧 schema 升级保留数量/来源/状态 | pass：schema 2→5，固定2行、来源/usage/状态、FTS；非所有历史发行版 |
| I08 | 失败回滚、未来 schema 拒绝 | pass：ALTER 后注入异常，逻辑快照不变；schema999拒绝且不改 |
| I09 | Markdown dry-run/apply/dedup/源保留、缺依赖报错 | fail：dry-run创建库；apply/dedup/源不变与缺pydantic明确报错通过 |
| I10 | 受支持恢复不复活删除 | pass：tests/test_recovery.py 全部通过，存活来源、删除幂等键、零凭据禁用目标、失败清理 |

本地检查通过 8/10（80%）；失败 1/10；blocked 1/10。**E00/E01 正式已验收 0/10（0%），未集成，不能标整个 E03 完成。** 总体主路线31.8%、PC-M1 83.3%（Gate B未通过）、MM12.5%不变。

Python矩阵：macOS15.7.3 arm64，3.11.11与3.12.8已测；其他>=3.11版本、其他OS/架构 not_tested。系统3.9.6低于要求，不纳入支持矩阵。无本地语义模型测试，没有用mock冒充模型/HTTP/宿主。

## 验证记录

最终 tested_sha：`345945585ae48efdf5002f6740830a39a88f65b2`，最终安装启动时 dirty=false；测试期间无产品/测试源码修改。

- 两版 `../test-venv/bin/python scripts/accept_install/run.py --python <绝对解释器> --output ../runs/python-<版本>-final`：退出2，仅 semantic-local-no-egress blocked。完整 argv、时间、OS/arch、wheel hash、环境freeze、命令退出码及日志位于 `evidence/python-3.11-final/`、`evidence/python-3.12-final/`；最终 report.json 是逐命令索引。
- `../test-venv/bin/python -m pytest tests/test_install_contracts.py tests/test_migrate_v02.py tests/test_recovery.py tests/test_embedding_providers.py -q`：退出1，55 passed、1 failed，日志 `evidence/targeted-final.log`。
- `../test-venv/bin/python -m pytest -q`（允许自有临时loopback）：退出1，375 passed、1 failed，日志 `evidence/full-regression-final.log`。唯一失败 `tests/test_install_contracts.py::test_markdown_dry_run_does_not_create_database`。
- 独立测试解释器：E03/test-venv，Python3.12.8；依赖完整版本 `evidence/test-environment-freeze.txt`。源码测试与wheel安装测试分开，不借用其他人venv。
- `evidence/manifest.json` 汇总实际命令、退出码、源码SHA、日志完成时间、输入fixture/源码指纹和全部证据SHA256；合成SQL与Markdown字面fixture位于测试文件，未交真实库或生成数据库。
- 原始失败保留：沙箱DNS安装失败；full-regression-01为5 failed/369 passed/1 error（其中5项HTTP被沙箱拒绝绑定端口）；full-regression-02为2 failed/374 passed（dry-run及R1修复前反例）；红→绿及历史矩阵均保留，不覆盖。历史working tree验证明确标记，不能当最终clean SHA证据。
- R1闭合：无guard直接probe现退出2且不创建palace；`guard-review-red.log`→`guard-review-green.log`；最终完整回归中该用例通过，两版四个正常probe均通过。作者依测试关闭R1，没有伪称独立审查了未来提交。

## 变更、缺陷与回滚

新增 `scripts/accept_install/run.py`、`probe.py`、`network_guard.py`、`tests/test_install_contracts.py`；仅本角色设计/测试文档与脱敏日志。逐文件清单由 READY 的提交范围及 `git diff --name-only BASE..HEAD` 获取。无 pyproject/CI/公共产品修改。

公共修复建议：`public-fix-request.md` 的 D1，dry-run两条初始化路径均会写库；E00 应分离只读预览、补空目录/旧库/CLI测试后合入，再重跑。没有隐藏失败、降阈值或提交产品修复。

安装阶段使用PyPI包下载，基础运行Python网络阻断，无凭据/付费服务/新模型。最终完整回归含真实本机HTTP进程（测试生成动态端口），安装探针含真实stdio，未使用真实Gateway/外部宿主/语义模型。全量测试有pytest-asyncio配置弃用警告，未改公共配置。

回滚：逆序revert新增工具/测试提交即可，不改变产品库schema。仅可清理E03自有venv/合成库；不回滚/覆盖用户库。恢复仍要求当前权威源，输出新禁用实例；代码revert不代表数据可降级。

## 需要 E00 的决定

登记本批为实现/证据已交回、验收仍有fail与blocked；先静态核验再执行。安排D1产品修复和I09复验；决定I06真实权重及隔离证据的后续安排。E01独立复跑，E00完成整合与审查前不提升主仓、不签Gate B。此批保留失败测试，直接cherry-pick后suite预期非绿；不可跳过该失败来合入稳定线。

证据归档提交：`cf264008e4c75d5474fae8f630c7cc96042f6196`（仅文档/日志/manifest）。最终交回材料经独立 `/root/e11_design_review` peer review 通过，无必改项；其核对96份证据文件及输入指纹，与两版安装和最终回归一致。此结论是交回文档审核，不是产品验收。
