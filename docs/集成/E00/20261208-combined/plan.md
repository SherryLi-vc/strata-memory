# 独立候选集成范围

依据统筹本轮派单：在既有 E03 组合候选 dde797a7ae727aa830f786e68f0aa33d1dbb5a1c 上，依序纳入 S1、E06 A和package-data、E05 MIR/Decision、E07 parser、E08私有双通道、E09区间数学切片。精确来源和逐文件SHA256见sources.json。

E03返修及dry-run公共修复已由基线包含，不重取其旧分支。各来源只导入相对125ea91产品基线的产品/测试差异与测试必要fixture；来源最终SHA包含此前实现提交，因此不只挑末次修复commit。E06导入配置/profile完整切片及打包修复。E07消费E05实际decision_contracts，无复制DTO。

不导入主库未提交材料、Budget、新Evidence公共DTO或生产后端输出。不升级主库/Gate。设计和单件已有证据引用各来源固定Git对象；实现审核由E11进行。

验证只做组合风险：一次组合回归（导入/命名/公共代码交互）、组合wheel检查包含六切片及五模板、安装后真实共享Decision/parser与profile最小验证。无真实HTTP/provider/付费调用，无E02容量运行。若有失败保留并按实际原因修复。候选固定SHA后供E01独立验收。
