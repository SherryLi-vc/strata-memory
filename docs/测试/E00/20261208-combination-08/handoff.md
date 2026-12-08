# 08 新组合作者制品交回

受测源码 `15f2877a06f1fba9325e467ef2d40ea9a43e89f0`。精确来源/审核/hash在 docs/集成/E00/20261208-next-combination：RS1 P/M、B1、Binding/Assessment、E08声明适配、来源标注及Decision/Budget键检查。E08原Git部分逐字保留，B1四文件与已审实现一致，无整仓cherry-pick。

固定组合233 passed /186 subtests，exit0，源码干净/依赖前后一致。只跑新导入纯DTO、E08声明消费、RS1假传输/数学、来源标注及实际E07 DTO依赖；不跑旧Git/容量/完整矩阵。B1原95及独立7项保持原SHA证据；本轮安装后另做真实迁移/发布/读回smoke，保持configured/local_admin_policy。

新wheel离线构建、隔离target安装，包内py/json逐文件与受测SHA匹配。安装后E05/E07 DTO、S2暂存/B1发布、完整Binding/Assessment→E08私有MATCH、RS1私有数学与五profile通过。MATCH不构成业务资格；网络provider只导入，未实例化真实发送；无key读取、云调用或默认factory启用。安装使用既有Python3.12依赖，非全新3.11/3.12矩阵。准确制品路径/hash见candidate.json。

S3-P1在09独立实现，不混入08制品。DTO桥接作者7c58bc4及其正式绑定由统筹并行接收，不以本轮结果替代该证据。新制品待统筹安排独立安装验收与E11精确绑定；不晋级主库/生产Gate。旧05制品已接受，不重复安装验证它。
