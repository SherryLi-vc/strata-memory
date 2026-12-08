# E03 设计独立审核

- 日期：2026-12-08（Asia/Shanghai）
- 审核人：独立子代理 `/root/e11_design_review`，经用户授权承担本次 E11 设计审核；不是设计作者。
- 仓库：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E03/strata-memory-dev`
- 分支：`engineer/e03`
- 审核代码基线：`125ea91c624671170fc87e308d307ae5e78c56a2`
- 审核文档：`docs/设计/E03/install-compatibility.md`
- 审核文档 SHA256：`b073ca33da3630f5a5dedc7fb7a7b240eee2675f44d41d1cf8029279aa96983a`
- 文档 Git 状态：新建未提交；按制度先完成文档 peer review，再由作者提交。设计提交的精确 SHA 由后续 handoff 绑定；本报告不编造尚未存在的 SHA。
- 任务书版本：`fec6c49e8c5622aab75c1220130600be36c62018`
- 集成协议版本：`10d79789581a734ec4b5e55292afac7e968d4ef1`
- 制度：`docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`

## 结论

**设计审核通过，可以按该文档内容进入 E03 范围内的实现。无设计阻断项。**

这只批准设计，不是实现质量、安装结果、本地模型无出站、E00 集成或 Gate B 的验收。设计正文的“待审核”表示送审时状态，本报告提供审核结论；若改动接口、范围或阈值，应重新审核相应增量。

## 核查依据与结果

读取设计全文、E03 任务书、制度指定版本，核对基线 `pyproject.toml`、CLI/入口、embedding local 实现、TruthStore 的 schema 初始化/迁移事务、Markdown 迁移与受支持恢复接口及现有恢复测试。核对该 clone 处于规定基线，变更仅为 E03 新建设计文档；未发现已有产品修改夹带于设计阶段。

1. 范围符合新增验收工具/测试/文档的所有权，公共依赖和存储修复交 E00，未授予发布、云模型或真实用户库权限。
2. base/remote 分离新 venv、wheel 安装与仓外导入、pip check/freeze 与源码/输入指纹能够排除源码树和旧环境污染；安装失败保留 fail，不假定依赖一定可用。
3. CLI 的 init 是交互入口，探针可以显式提供合成输入；stdio 使用真实 MCP 握手，未将 mock 宣称为进程验收。remote 的固定版本检查符合现有 extra。
4. 旧配置的历史 siliconflow 兼容与基础本地默认行为分开，不用“配置 local”替代网络拦截。hashing 与本地语义模型分别验收，I06 缺权重/监控保持 blocked。
5. 合成 schema 升级/失败事务回滚与 Markdown 逐条导入分开，避免夸大原子性。未来 schema 拒绝符合当前初始化逻辑。
6. 恢复明确要求当前权威源，保留删除语义、新目标禁用与零凭据，不承诺原地降级或源库丢失恢复。
7. 固定十项结果与缺 Python 版本记录，测试次数不当作项目进度；交回 SHA/READY/纯文档末次提交安排符合 E00 协议。

## 实施检查提示（不改变设计，不阻断开工）

- 清除继承的 PYTHONPATH 后，应仅注入受控 guard 路径；对 CLI 和 stdio 分别验证 guard 已生效，不能只检查父进程。自检与正式运行事件分文件记录。
- CLI 返回零并不必然代表 doctor 健康，解析 JSON 结果断言。stdio 工具列表应与冻结基线预期对照，避免只断言非空。
- schema 2 fixture 应包含一致的旧 FTS 数据/触发器或明确测试重建缺口，不能把新建空 FTS 造成的检索缺失伪装成已迁移成功。回滚比较逻辑快照，不要求 WAL 字节完全不变。
- 缺依赖诊断应在额外的隔离负向场景验证，保留 base/remote 实际安装失败的原始结果。
- 本次未运行测试、未下载任何模型、未访问真实数据库。实现审核仍须读取最终代码与真实运行日志。
