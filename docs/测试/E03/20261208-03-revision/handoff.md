# E03 D02 / guarded probe 返修交回

日期2026-12-08（Asia/Shanghai）；task_id E03，batch_id `20261208-03-d02-probe-revision`，kind implementation。此批为返修及设计补充，不是正式候选安装交回。旧两批与原失败全部保留。

## 仓库及版本

仓库 `/Users/vizhangkk/Desktop/strata memory/parallel-development/E03/strata-memory-dev`，分支 engineer/e03。

- 本批base `f8fbb12540d930ab08d7e6fd35b9a93ff7fcc6ce`，原产品基线 `125ea91c624671170fc87e308d307ae5e78c56a2`。最终HEAD由仓外READY给出。
- 派工 `fec6c49e8c5622aab75c1220130600be36c62018`；OpenRouter增量 `f6e7fc071ed6ae74c4a28d241ae98244f0794c63`；原交回协议 `10d79789581a734ec4b5e55292afac7e968d4ef1`；此次E00调度 `ad5fc486885eff8ef8dd52adc7233554205852bd` 及最新 `d2a3c47125f72948522f727d5685354a4c5a8f3c`。
- 设计 `docs/设计/E03/2026-12-08-D02与probe返修.md` @ `207b9b6e8d93ad652bec7f758ddaa140d613dd53`。
- 独立同行设计审核 `docs/设计/E03/2026-12-08-D02-peer-review.md` @ `8364ba281ed602d71f4aa70df507e1d803d133aa`，绑定上述设计SHA；预审通过。该子代理不是指定E11正式增量签核人，D02正式关闭仍待E11/E00。
- 实现初版 `5263114bb37f1c36b89b5a48b0470435f6f2a8ab`；审查修复 `4cf0cf7eb1452f37c73857270a9a5f837e72f6be`。
- 原始本轮整体代码审查 `implementation-review.md` @ `ef492a503b2243550560846af38c761143673861`，对象5263114bb37f1c36b89b5a48b0470435f6f2a8ab如上，needs_changes两项均以修复和反例测试闭合，不回改历史审查结论。
- 最终 tested_sha `ef492a503b2243550560846af38c761143673861`。后续仅文档/证据，不修改产品或脚本；证据提交精确SHA由READY.evidence_sha给出。
- 全部增量有序提交见READY.ordered_commits；旧7笔不得当新批重复cherry-pick。

## 设计覆盖与依赖

D02补充 OR01无key明确缺失/规则或Null降级且不出站；OR02关闭零key读取、零远端/decision模型初始化、零出站；OR03预算耗尽零key读取/出站、明确规则或Null；OR04 base/Lite不引入云端强依赖。只定义语义观察及计数哨兵，未猜DTO/公开配置字段/错误码。

E05 Decision数据/降级权限、E06配置/Router/secret/预算、E07adapter/transport契约均未取得冻结ID与SHA，OR01–OR04全部blocked。READY.required_contracts为空表示本次工具没有消费新公共API，不代表OR依赖已满足；未冻结依赖单列unresolved_dependencies。

I01–I10分母10维持，增量OR分母4，总v2分母14。正式已验收0/10 + 0/4 = 0/14；D02设计修订已交，正式关闭未签。旧I01–I10的本地8通过/1失败/1blocked是历史范围结果，本批只复核返修与诊断，不拿它宣布新候选已验收。I06真实语义/native无出站仍单独blocked，不以hash/Python socket guard代替。

## 实现、测试与失败证据

变更仅E03：`scripts/accept_install/probe.py`、`run.py`、`tests/test_install_contracts.py`，及E03设计/测试文档。无公共产品/DTO/依赖变动，dry-run修复仍由E00负责。

probe现在先验证实际guard、显式hash/local、禁止运行时、所需依赖/remote固定版本与venv来源，再产品导入和模型构造；缺hash/非local/运行时存在均立即退出2且不创建palace，不只是记录失败。hash参数显式传入模型构造。负例用实际guard子进程+导入哨兵和伪造metadata/模块，不安装模型、不发付费请求。

两项本轮审查修复：源码快照按实际文件类型及父链识别链接/缺失，不跟随替换链接，变动列fail且保留report；dry-run CLI即使断言失败也先存完整stdout/stderr、命令/退出码/时间、前后快照。新增用例证明删除tracked文件仍输出失败report，旧wheel四个诊断也实际归档子命令证据。源码快照是前后完整性检测，不是任意并发写入的原子快照保证。

| 运行 | 实际对象 | 退出/结果 |
|---|---|---|
| 初版定向/完整 | 5263114bb37f1c36b89b5a48b0470435f6f2a8ab | 63 passed/1 failed；383 passed/1 failed |
| 最终定向 | ef492a503b2243550560846af38c761143673861 | 68 passed/1 failed，exit1，无skip/error |
| 最终完整 | ef492a503b2243550560846af38c761143673861 | 388 passed/1 failed，exit1，无skip/error |
| 旧wheel诊断，3.11/3.12各base/remote | 旧已安装wheel源345945585ae48efdf5002f6740830a39a88f65b2 + 本批工具ef492a503b2243550560846af38c761143673861 | 四个exit1；仅cli-migrate-dry-run失败，其余guard/hash/config/CLI/stdio检查通过，实际网络事件0 |

上述最终源码唯一失败仍为 `tests/test_install_contracts.py::test_markdown_dry_run_does_not_create_database`。尚未把E00公共修复导入本作者分支，故严格保留失败。旧wheel的dry-run预期创建库，完整子命令输出与快照保留；这些不是重新安装，不是E00候选复测，不冒充缺失结果。

源码测试命令：`../test-venv/bin/python -m pytest tests/test_install_contracts.py tests/test_migrate_v02.py tests/test_recovery.py tests/test_embedding_providers.py -q` 和 `../test-venv/bin/python -m pytest -q`；full经授权使用本机临时loopback。环境为E03独立test-venv Python3.12.8/macOS arm64，完整依赖/environment hash、准确argv/cwd、UTC与上海起止、退出码、日志SHA、前后源码SHA/tree/文件hash/clean状态均见 `evidence/20261208-03-final/{results,environment}.json`，source_unchanged=true。

旧wheel仅自有现存安装诊断，准确解释器/wheel hash/原source_sha/本次tool_sha、逐进程命令/时间/日志见 `evidence/20261208-03-final-old-wheel/`，每profile的 `dry-run-command.json` 含失败时完整stdout/stderr。原初版缺少此子输出的证据原样保留，不回填伪造原运行。初次开发红绿日志缺精确开始时间，只是开发诊断，明确不当正式验收。文件完整hash见manifest.json；不包含生成DB/venv/cache/真实凭据。

## 候选状态及E00动作

正式组合candidate_sha=null，安装阶段blocked。E00最新派单明确必须先收本次返修，创建同时含公共dry-run修复 `15cb29aa88c15531e5eb0ccd90665fb3ab3cbca4` 与E03返修的隔离候选，并给出完整SHA。不能用单独修复、旧wheel或自造集成SHA替代。用户已授权本聊天直接联系E00，收到候选后另建自有完整clone、全新build/base/remote venv，重新wheel构建和Python3.11/3.12安装；新证据另批交回。

请E00静态接收本批，安排指定E11审核D02及本轮修订，给候选仓库与完整SHA。此批不要求提升主仓，Gate B未通过。回滚E03增量可逆序revert工具提交；不操作真实库，代码回滚不等于库降级。总体31.8% / PC-M1 83.3% / MM12.5%不变。

证据提交：`d094adcc713a5a43d363cde300e165b03274b8b5`。最终材料经独立同行 `/root/e11_design_review` 核对通过，43份证据/输入指纹与结果一致；不是E11正式关闭或E00集成批准。
