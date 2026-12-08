# E03 干净安装与兼容回归设计

日期：2026-12-08（Asia/Shanghai）。状态：待独立 E11 设计审核，审核通过前不实现。

## 依据与范围

代码基线 `125ea91c624671170fc87e308d307ae5e78c56a2`；派工 `fec6c49e8c5622aab75c1220130600be36c62018`；E00 协议 `10d79789581a734ec4b5e55292afac7e968d4ef1`；制度 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。本仓绝对路径 `/Users/vizhangkk/Desktop/strata memory/parallel-development/E03/strata-memory-dev`，分支 `engineer/e03`。

覆盖 SM-004/007、PC-10 U01/U14/U16 的安装兼容证据；不签完整 UAT、Gate B 或真实宿主验收。只新增 `scripts/accept_install/`、`tests/test_install_contracts.py`、`docs/设计/E03/`、`docs/测试/E03/`。公共产品、依赖和 CI 文件不改，发现缺陷以建议交 E00。

## 交付接口

1. `scripts/accept_install/run.py --python ABS --output NEW_DIR [--wheelhouse DIR]`：标准库驱动，给定现有 Python，创建全新独立 build/base/remote venv，构建 wheel，再从 wheel 安装基础包及 remote extra。输出目录必须不存在；不得覆盖或递归删除用户目录。无 wheelhouse 时允许 pip 获取包（不下载模型），有 wheelhouse 时 pip 使用 `--no-index --find-links`；基础运行测试始终阻止网络。Python 版本不满足 >=3.11 时明确不支持。每个解释器单独运行、单独结果。
2. `scripts/accept_install/probe.py --output PATH --palace NEW_DIR`：在已安装 wheel 的解释器里从仓外 cwd 运行；清除 PYTHONPATH 和 STRATA_* 等继承配置，显式使用合成 palace。检查包路径位于 venv、版本、metadata、旧配置、CLI、真实 stdio MCP 初始化和工具列表，基础 hash embedding。CLI/stdio 子进程也启用网络阻断。
3. `scripts/accept_install/network_guard.py`：通过独立 sitecustomize 注入 Python socket connect/connect_ex/sendto/getaddrinfo 拦截，记录事件类型和计数，不记正文/凭据。自检故意发起出站，确认被拦；实际探针出现任意出站尝试判 fail。该边界仅证明被注入的 Python 进程；不把它当成本地 native 模型无出站的证明。
4. `tests/test_install_contracts.py`：独立合成 SQL/Markdown fixture；真实 storage/config/migration/recovery API，无生产库。验证 runner 结果聚合、错误路径和网络 guard（如实现需要辅助函数）。

runner 的结果 `report.json` 含 schema_version=1、source_sha、dirty 状态、时间、OS/arch、解释器版本、命令 argv/退出码/日志相对路径、wheel SHA256、pip freeze、输入文件 SHA256、每项 pass/fail/blocked/not_tested、backend 与限制。退出码 0=所有必需检查 pass；1=实际安装/测试失败；2=前置条件缺失或仍有 blocked；参数错误使用 argparse 的 2。fail 优先于 blocked。局部安装失败记录失败、继续无依赖的阶段，绝不当 skip/pass。超时记录 fail，清理仅本进程拥有的子进程；不停止他人服务。

## 数据流与依赖

固定 Git SHA → 独立 build venv → wheel + hash → base/remote 两个新 venv → pip check/freeze → 仓外探针 → JSON 与脱敏日志。新 venv 不使用 system-site-packages、不复制其他 venv；临时目录包含空格用 argv 数组处理。安装允许包索引出站，与运行阶段网络阻断分开。没有可用依赖缓存且网络失败时保留 fail；不借用既有环境宣称干净安装。

产品接口仅依赖代码基线，无 E05 等新契约。pytest/pytest-asyncio 用于测试环境，不算基础 wheel 运行时依赖。真实 stdio 用已安装 mcp ClientSession/stdio_client，不启 HTTP 端口；remote extra 验证 metadata、导入、入口帮助及 pip check，HTTP/Gateway 端到端归 E01/E12。基础包 installed distributions 不得含 torch/tensorflow/onnxruntime/fastembed/sentence-transformers/chromadb；同时核对 wheel 依赖不默认引入这些模型运行时。

## 兼容与迁移 oracle

旧配置三类：无 config（默认 local）、存在旧 config 无 embedding 块（保留历史 siliconflow）、显式 provider（保留 provider/endpoint）；检查配置加载不发请求，不把旧 cloud 配置当作已验证离线。

合成 schema 2 数据库使用冻结的独立 SQL fixture（不从当前 DDL 删除列生成）：至少 active/archived 两行，固定 ID、source、正文、tenant/user、计数；升级至 schema 5 后字段值、状态、FTS、数量保持。升级期间在新增列后注入异常，比较 sqlite_master + 表行的逻辑快照，确认 DDL/版本/数据事务回滚；SQLite journal_mode/WAL 文件字节变化不冒充数据丢失。高于当前 schema 的库拒绝打开且逻辑状态不变。明确这是合成旧库，不宣称覆盖所有历史发行版。

0.2 Markdown 迁移：dry-run 不写、apply 导入、再次执行去重、source=migrate_v02、源文件 hash 不变；错误输入必须报告失败，不把部分导入宣传成全量原子回滚。SQL schema 升级事务与 Markdown 逐条导入分开陈述。

受支持恢复复跑 `tests/test_recovery.py`：备份后删除，restore 到不存在新目录；已删事实及幂等请求不复活，存活项来源保留，新 registry 无凭据且禁用，异常只清自己新目录。旧二进制不保证支持新 schema；回滚部署代码不能回退数据库。源库丢失恢复/在线回切/物理擦除不在范围。

## 验收矩阵（固定 10 项）

| ID | 验收 | 方法与失败判据 |
|---|---|---|
| I01 | 基础 wheel 干净安装 | build/install/pip check 任一步失败则 fail，模型运行时存在则 fail |
| I02 | remote extra 干净安装 | 独立 venv、固定 extra 版本一致、入口与导入可用 |
| I03 | 旧配置兼容 | 三类配置逐字段断言，不触网 |
| I04 | CLI/stdio 兼容 | 帮助/init/doctor/stats/export 与真实 MCP 握手、工具名；错误/超时 fail |
| I05 | 基础离线流程 | guard 自检通过，真实 hash 向量与基础流程，实际阶段出站计数为零 |
| I06 | 本地语义 embedding 无文本出站 | 需要既有权重及覆盖 native 的网络隔离/监控；缺任一 blocked，不下载新模型，不以 hash 代替 |
| I07 | 合成旧 schema 升级 | 数量/来源/状态/FTS保持、版本升级 |
| I08 | 升级失败回滚及未来 schema 拒绝 | 注入异常后的逻辑快照不变、拒绝未来版本 |
| I09 | Markdown 迁移及缺依赖错误 | dry-run/apply/dedup/源不变；隔离缺依赖进程非零且明确诊断，不能掩盖安装失败 |
| I10 | 安全恢复删除语义 | 现有受支持恢复测试在 E03 独立环境复跑并归档 |

Python 3.11/3.12 是声明 classifier，>=3.11 其余现有可用版本也记录；只运行本机已有解释器，不安装新 Python。未找到版本为 not_tested，不能因找到单一版本声称全矩阵通过。本地语义模型默认 blocked，必须有真实可复核出站证据才升级。产品总体百分比不因设计或测试数量改变；E03 已验收/10 与本地通过/10 分列，E00 未集成不标整个任务完成。

## 实施及测试顺序

设计 peer review → 设计提交及审核证据 → E00 design 批次 → 编写定向契约测试/fixtures → runner/probe/guard 实现 → 定向 pytest → 可用版本独立安装矩阵 → 恢复与相关回归 → 独立审查 → handoff 和 implementation 批次。预计 4 个工作单元：设计审核、迁移测试、安装探针、证据交付；时间取决于依赖下载与审核，不承诺真实模型验收。

测试方案包括：错误退出/timeout/已存在输出目录、禁止继承配置、guard 子进程传播、自检不污染正式计数、wheel 在仓外导入、失败结果不可聚合为 pass，以及上述迁移不变量。发现产品缺陷不降低阈值；归档失败日志和公共修复建议，E00 修复后重新构建测试。

## 交回与回滚

设计/实现/测试证据分开 SHA；源码测试先提交，证据记录 exact tested_sha，末尾 handoff 为纯文档提交。仓外交回 `parallel-development/submissions/E03/<unique-batch>/`，临时目录写齐、改最终名，最后 READY。提交列表按顺序、报告 SHA256、环境/数据指纹齐全。只删除本人可重建 venv/合成数据作为清理；git revert 仅回滚新增验收工具，不操作任何真实库。安装原始日志留 E03 自己运行目录，交回仅脱敏证据，不附数据库/venv/模型缓存。
