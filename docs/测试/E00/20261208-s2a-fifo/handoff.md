# S2A-CLI-FIFO-01 定向修复

实现/受测SHA：f3db96313dcbff3e418702d6d55bc9de7d6fc53a。先新增真实0600 FIFO无writer的CLI子进程测试，旧实现3秒超时失败（red.log）；随后在O_NOFOLLOW之上增加O_NONBLOCK，再fstat拒绝非regular，原owner/nlink/模式/size/读后身份检查不变。子进程超时由subprocess.run终止并reap。

固定源码定向 -k cli 结果见stdout.log，命令/起止/退出/依赖见result.json；不重跑54/199或kill竞争。原红轮为工作树测试增量，未单独固定提交、没有完整起止指纹，明确不把它作为完整正式运行证据；定版绿轮完整记录。

新wheel尚未构建，旧4203363制品不含本修复。按统筹要求待Decision/Budget/R2汇合再必要构建。Reference纯引用已导入但未声称经过本次CLI验证。S2-B1是独立设计，不附带任何实现许可。
