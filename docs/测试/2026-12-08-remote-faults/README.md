# PC-10 真实HTTP并发和断线验证

2026-12-08；设计4ccf013，实现cb6c988。独立审核与执行方均实际运行4项loopback测试通过。无产品默认配置修改、无真实数据或外部模型。

- 默认8并发上限：20个真实HTTP请求，闸门确保8个入场、12个503，释放后服务可继续使用、workers/active归零。
- 默认60次窗口：第61请求429并提供Retry-After，另一binding独立计数。
- 测试容量profile max_concurrency=24/requests_per_window=1000：20个相同key写入返回同一ID，事实/ledger各1条；同key不同payload冲突、另一binding不可读。
- 原业务事务已返回后关闭真实TCP，不接收响应；释放服务响应并关闭服务，重建新服务实例后重试原key返回原ID，DB无重复。

事件闸门明确commit后、response前时序，不能以丢弃Python返回值替代断线。服务实例在同一测试进程中的独立线程运行，不冒称独立OS进程竞争或Paperclip Gateway容量。所有新服务/客户端均finally关闭；临时库由pytest隔离。全量363项通过见相邻safe-recovery/full-suite.log。
