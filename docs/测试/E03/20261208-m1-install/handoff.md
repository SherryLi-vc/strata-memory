# M1 独立安装增量交回

产品 `4dd6cc29d5681e7aa8273051f7d4bc9b149981d7`；wheel SHA256 `4b16e1591dd5716f5231f7b0beda73d103fb8d1968e51404c559b4b627643c87`。独立测试源码 `8259fed81bd4585fbb1a1172b5b03e06b8aa182f`。制品/源码完整清单见 binding.json。

新自有安装目录真实 pip --no-index --no-deps 安装成功，Python 3.12.8 借用已有依赖环境，非新建全依赖虚拟环境矩阵。仓库外运行，93 个 Python/JSON 包文件全部与固定 Git 产品及安装后字节一致，五模板齐备；52 个实际载入模块全部来自 installed。Requires-Dist 与前次独立验收05 wheel完全一致，复用历史3.11/3.12安装矩阵，不重建wheel、不下载。依赖比较/完整包集合及运行后hash复核见 verification.json。

5 passed，0 failed：默认None recall不新增schema；显式离线controller无grant零MockTransport调用，来源仍caller_asserted/not_checked，真实facade JSON投影一致及R2两键、不泄露原始来源、跨binding拒读；两种S3 marker分别拒绝open_existing及旧句柄降级，文件不变；安装包真实S3 prepare/abort永久control_prepare_only且无APPLY；固定作者R2相关性主排序用例在安装包上单项重跑（合并冲突风险）。其他四项断言为E03独立安装测试。复用此前S3五例、作者WC既有证据，不重复矩阵。

系统 deny-network sandbox，临时合成资源，未读取真实key、未调用真实模型/API、未运行容量/宿主。日志保留pytest_asyncio默认scope弃用警告，不影响退出0；没有失败重试或产品修改。所有命令/环境/起止/退出/stdout/stderr和helper源码hash均附；既有历史失败证据未改变。

此结论仅M1离线安装与限定合并风险，不提升I06/OR/Gate B/生产授权。正式整体接收由统筹/E11；本轮完成后停止，不另开路线。
