# M1 离线候选交回

分支 `milestone/m1-offline-integration`，产品源码 `4dd6cc29d5681e7aa8273051f7d4bc9b149981d7`。基线08 + S3-P1 bc8c72ad + W-A/B/C 0b4180e0（包含3edbecbe修复）。正式源码许可：S3 578395d041d76c936a888d2ede1f8bf7564df0ea，WB 77793a4a561a64f1dedd86f6e6dd64e503799c07，WC 3914c493ac0ab2003441768a6418250f655980fe。

## 集成增量

按三方增量纳入，未整文件覆盖旧基线。保留R2 `_recall_rank_key`及remote两键投影；提取来源标注私有helper，W-C在delivery_guard事务内使用，默认路径沿用；open_existing初始化PermitAuthority并保留mode=rw、控制库拒绝及S3两标记。WB提交和锁边界保持。精确文件来源及集成hash见../../../集成/E00/M1/sources.json。

## 验证

固定产品源码210项受影响测试通过，依赖前后指纹相同。一次新wheel构建/安装，包内Python/JSON逐项匹配产品源码，五模板齐备。17项隔离安装smoke通过；所有已导入strata_memory模块来自安装target。无网络/真实模型/容量运行。首次smoke脚本换行转义语法错误，保留失败脚本、退出1日志及修复后的退出0；未重建wheel或重跑源码矩阵。首次Ruff命令工作目录错误报E902，正确候选目录执行后修复2项import顺序；发生于固定产品提交前。

Wheel SHA256 `4b16e1591dd5716f5231f7b0beda73d103fb8d1968e51404c559b4b627643c87`。制品位于 `/Users/vizhangkk/Desktop/strata memory/parallel-development/E00/candidates/20261208-10-m1/verification-wheel-01/wheel`。此目录日志含真实argv、起止时间、退出码；source-dependencies文件记录环境。17项作者smoke不能替代独立安装验收；M1整体仍待统筹/E11接收。

## GitHub同步说明

当前仅本机分支，未push。origin为本地候选克隆来源，不是发布地址。用户已确认目标 https://github.com/SherryLi-vc/strata-memory；由统筹发布此分支，E00不push本地origin。同步需保留产品SHA、后续证据提交SHA、源码清单和wheel哈希；文档/证据提交未改变该wheel产品源码。README中本地checkout命令不代表远端已存在。未发布release或PyPI包。

## 交付边界

M1是离线合成授权/MockTransport的集成候选，不是Gate B或生产验收。S3永久control_prepare_only，无APPLY。B2、真实模型、容量和生产启用排除。完成最终M1验收后暂停整体推进，等待用户安排。


## 统筹最终验收记录

M1 限定技术验收已完成。产品源码及 wheel 不变，E03 最终独立安装 5 项通过，93 个包文件和52个导入路径已核对；E11 最终裁决 c7d6656e896cc4f4be8d1dbcfada2d7fdeb6000c。上文“待验收/目标待确认”为作者交回时状态，现由本段更新。目标 https://github.com/SherryLi-vc/strata-memory，分支 milestone/m1-offline-integration。固定证据见 [最终裁决](../../../审查/E11/20261208-81-M1-final/handoff.md) 和 [独立安装](../../E03/20261208-m1-install/handoff.md)。统筹仅同步这个分支；无main合并、release或PyPI发布。M1之后整体暂停，待用户下一指令。
