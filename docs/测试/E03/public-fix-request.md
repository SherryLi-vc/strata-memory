# E03 → E00 产品缺陷建议

产品基线：125ea91c624671170fc87e308d307ae5e78c56a2。
复现测试：`tests/test_install_contracts.py::test_markdown_dry_run_does_not_create_database`。

## D1：Markdown dry-run 创建并可能升级真实库

`strata_memory/ops/migrate_v02.py:migrate_palace` 在 dry_run 且未传 store 时仍调用 `ensure_palace` 和 `TruthStore(truth_db_path(palace))`；前面的 config 默认分支也调用 ensure_palace。TruthStore 初始化会创建表、迁移版本并清理历史查询审计。即使输入为空的既有临时目录、dry-run 未导入事实，也创建 truth/strata.db；CLI 却声称 No writes performed。该行为违反 E03 I09 的不写判据。

E03 不改超出所有权的产品模块。建议 E00 在独立设计/修复中将 dry-run 分离为无初始化、无 schema 升级的读取路径：不存在库时直接预览；存在旧库时只读查询兼容字段，禁止调用带写副作用的 TruthStore 构造；真实 apply 保持已有流程。拒绝不兼容的只读旧库时要明确失败，不能偷偷升级。只修末尾 dry_run 分支不够，需同时去除 config 分支的目录初始化副作用。

验收至少包含空目录、已有旧 schema 库、配置存在/不存在、已传 store、CLI dry-run；比较目录清单与库逻辑快照，确认既不创建也不升级/改写/清理。apply 与幂等去重另测。错误中止不能宣称回滚已导入的 Markdown 行。

本次没有提交产品修复补丁，不把建议当成已修复。待 E00 合入具体 SHA 后，E01 应使关联证据过期并复跑 I09 与受影响回归。
