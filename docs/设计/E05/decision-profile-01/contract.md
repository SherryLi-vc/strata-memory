# Decision/profile 精确合同提案 D01

2026-12-08，Asia/Shanghai。仅设计，implementation=null，review=null，freeze=null。候选ID `strata.decision/1`、`strata.jev-profile/1`、wire构造版本 `jev-wire/1` 均不是已冻结ID。独立于Budget、MIR、权限后端送审，不要求这些产品实现先完成。

仓库 `/Users/vizhangkk/Desktop/strata memory/parallel-development/E05/strata-memory-dev`；本文路径 `docs/设计/E05/decision-profile-01/contract.md`。需求源：E05-A §5/6 @57e1e5d1c8a27ae6edfe3539d87b44f84335fcef；主仓派单 `docs/集成/E00/20261208-08-combined-candidate/Decision-Budget分项派单.md` @21d2f1ebec9f531db7ed86e35a2a44faeff43667。E07私有映射固定其独立仓 `docs/设计/E07/在线适配设计.md` @2b0fd91a57e434a8f0c1e3d6aaf3d2280540fbdb；wire形状依据该版同仓 `docs/测试/E07/fixtures/jev-cases.json`，不是重新查供应商现网行为。实际alpha HTTP、身份映射和付费另审。

本稿取代旧shared-contracts.md §7的Decision精确字段部分及E05-A附录未定细节；不修改A纯MIR许可。新增选择供E06/E07逐字段确认、E11分项审查、E00冻结。下列“必须”均为提案规范，不是已经生效的消费者接口。

## 1. 共同规则及边界

仅纯不可变DTO、解析、响应关联校验、规范请求bytes构造；无环境/key/网络/时钟/账本访问。返回ok只表示结构候选可用，不授授权、校准或审批。所有声明式source/model/provider/版本/refs都不产生信任。E07-A未来只假transport；真实发送仍由E06和E00另审控制。

对象未知键拒绝，字段未标“可省略”者均required；nullable只允许明确null，不以缺字段代null。不trim、不大小写转换、不Unicode归一化。字符串禁NUL和非Unicode scalar（孤立surrogate）；ID非空、无首尾空白、≤128码点；文本除显式非空外允许空串，保留所有空白/换行。输入JSON拒重复键/NaN/Infinity/无效UTF-8/BOM；字节边界先检查，原始解析深度≤16，再字段计数，再复制。Mapping仅标准dict/list/tuple/只读Mapping，不接iterator、自定义编码对象；冻结所有嵌套容器且重建已有DTO，不留可变别名。

公共输入完整紧凑UTF-8 JSON≤1MiB；JEV另有最终wire≤65536、原响应≤262144。构造前有界预检，不能静默裁剪。整数type严格非bool，token≤2^63−1（本提案资源上限），超过拒绝不截断。通用Question ID≤128；JEV专门收窄ASCII 1–64。

`Number`：JSON有限数字，Python值为不可变Decimal；原始JSON按词法解析Decimal，bool/字符串拒绝。Python构造仅int/Decimal，禁止float以免误当wire精确词法；这是本精确提案的新入口选择，需消费者确认。数字词法≤128字节、普通十进制展开≤128字符，先检查指数与展开长度再分配；不依赖默认Decimal精度进行校验。范围/概率求和/加权比较用整数系数或足够精度Decimal，绝对容差精确为Decimal('0.000001')，包含边界，无相对容差。公共cost是字符串，不能与Number互换。

`UtcTime`：required UTC RFC3339 `YYYY-MM-DDTHH:MM:SS[.ffffff]Z`，可选小数1–6位；Python aware UTC datetime。禁无时区、非法日期、闰秒；DTO不得读系统时钟。`NullableID`为ID|null；未知只用null，字符串unknown不能替代未知。opaque合法业务ID恰为unknown时不据字符串猜状态。

## 2. 请求的完整公共结构

所有表中字段均required，除明确注明可省略。JSON字段名就是Python属性名；标constant只接受该值。没有任意metadata。

| 类型 | 字段：类型/约束 |
|---|---|
| DecisionRequest | contract_version: constant `strata.decision/1`; request_id: ID; purpose: ID（用途标识，仅声明，不校验权限）; state: str≤16000; questions: tuple[Question]长度1–32、ID唯一、保序; model: RequestedModel; scope: DecisionScope; authz_snapshot_ref: NullableID; reservation_id: NullableID |
| RequestedModel | gateway: ID; requested_model: ID |
| DecisionScope | tenant_id: ID或空串; user_id/binding_id/project_id/memory_space_id: ID; module_id: NullableID。六键required。仅本合同内的结构类型，字段与MIR Scope同形但不依赖未冻结Python类，更不叫TrustedBinding |
| NoulQuestion | id: ID; type: constant `noul`; instructions: 非空str≤4000；没有criteria |
| ChoiceQuestion | id: ID; type: constant `choice`; instructions: 非空str≤4000; criteria: tuple[ChoiceCriterion]长度2–32，label唯一，保序 |
| ChoiceCriterion | label: ID; description: 非空str≤1024 |
| ScoreQuestion | id: ID; type: constant `score`; instructions: 非空str≤4000; criteria: tuple[非空str≤1024]长度2–32，描述唯一，保序 |

authz_snapshot_ref/reservation_id可null，使纯输入和wire限额能在预留前完成；结构接受null不允许实际发送。存在字符串也不是有效授权/预留；真实Router须从自身受信上下文核对并另行绑定，不能直接相信模型字典。purpose/scope/refs/request_id均不进入供应商wire。没有本稿未定义的candidate refs/权限向量：它们保留在未来E00服务Context，不能为让E07解析而伪造后端字段。

## 3. 公共响应、答案和费用观测

| 类型 | 字段：类型/约束 |
|---|---|
| DecisionResponse | contract_version: constant `strata.decision/1`; request_id: ID必须等请求; status: `ok|unavailable`; reason: DecisionReason|null; answers: tuple[Answer]; model: ModelIdentity; usage: Usage|null; generated_at: UtcTime |
| ModelIdentity | gateway/requested_model: ID且等请求; actual_model/provider/model_revision/calibration_revision: NullableID。required键可null，不补配置revision/provider |
| Usage | input_tokens/output_tokens: 非负严格int≤2^63−1或null; cost: UsdText|null。各键required |
| NoulAnswer | id: ID; type: constant `noul`; noul: Number∈[0,1]; confidence: Number∈[0,1]或null；没有probabilities |
| ChoiceAnswer | id: ID; type: constant `choice`; choice: 该题label; confidence: Number∈[0,1]或null; probabilities: tuple[Probability]或null |
| ScoreAnswer | id: ID; type: constant `score`; score: Number∈[0,N−1]; confidence: Number∈[0,1]或null; probabilities: tuple[Probability]或null |
| Probability | key: ID; value: Number∈[0,1]。choice按criteria label顺序；score按字符串索引0..N−1顺序，键集合精确匹配且唯一 |
| CostObservation | request_id: ID等请求; reported_model: NullableID; usage: Usage|null; raw_cost_lexeme: str≤128或null; cost_state: `known|unknown`; origin: constant `untrusted_provider_claim` |
| DecisionParseResult | response: DecisionResponse; cost_observation: CostObservation |

UsdText：ASCII `^(0|[1-9][0-9]*)(\.[0-9]+)?$`且长度≤128，保留输入原文，不接受符号/指数/空白/负零/NaN/Infinity/JSON数值。None=未知，"0"=已知数值零（仍未证明可信计费）。这是Decision的词法依赖全文复制，不等待Budget冻结；Budget将引用同一规则，不在此实现状态/结算。

ok要求reason=null，answers与请求ID/类型一一对应、按请求顺序输出，数量完整。unavailable要求reason非null且answers=空tuple，不能保留可采纳的半批答案。通用ok允许usage=null或成员null、actual_model/provider/revisions=null；调用JEV profile的校验器才施加§4。

可选概率缺失映射null，不补均匀/零分布。存在时总和差≤1e−6，choice选项须为最大之一（严格最大比较，不用容差容许较低选项），score与索引加权期望差≤1e−6。只接受完整分布，缺键/多键/重复键均DECISION_MISMATCH。

generated_at由调用方明确传入的observed_at产生，表示本次解析观测时刻，不是供应商验证或权威签发时间；拒绝隐式now()和用该字段证明新鲜。公共model字段只从合法来源值映射，非法可选值使业务失败并将该字段null，不将原值回显。

CostObservation独立保留可用费用：在完整原JSON语法有效、usage.cost词法为JSON number、非负且展开≤128时转成UsdText，raw_cost_lexeme保留原词法（包括指数）。known仅表示本次数值解析可用，不是账本已核验、可信Usage或可结算证明。输入/输出tokens分别解析，非法成员为null并使profile业务失败，但不抹掉仍有效cost。JSON语法坏、重复键、响应超限时整份观测unknown/usage=null/raw=null；不能从未可信解码片段抢救账单。

DecisionParseResult关联不变量：response.usage与cost_observation.usage必须值完全相等（含各null/词法字符串），只构造一次并共享不可变值或值相等副本；答案/身份失败只清空answers，不改该同次费用观测。known时raw_cost_lexeme非null，按JSON数字词法精确解析/展开后的UsdText须等于usage.cost的精确数值；raw=null不能known。reported_model必须等同次合法提取后的response.model.actual_model（无法提取二者均null，合法错模型二者保留同一声明）。两个request_id必须等请求。公共构造器重验这些关系，不能拼接不同请求/费用。它们仅表示结构一致，不证明账单可信或可结算。

raw_cost_lexeme只有合法费用才保留；负零（原词法以'-'开头且数值为0）拒绝。词法可正指数/负指数，但先算展开长度，不能用float后str；例如4.2e-6→"0.0000042"，0→"0"。此规范禁止任何词法符号成本为负；wire正号不合法JSON，JSON字符串成本不接受。unknown观测usage可含合法token且cost=null，raw=null；known必须有usage且cost非null。解析失败不带provider原body/错误repr。

## 4. JEV profile/1

profile_id constant `strata.jev-profile/1`，wire_version constant `jev-wire/1`；静态规则，不允许请求改写参数。

- gateway精确`openrouter`；requested_model与合法响应actual_model精确`typesafe/jev-1.14`，不fallback/latest。
- Question ID匹配ASCII `[A-Za-z0-9_-]{1,64}`；1–32题；choice/score各2–32；state≤8192；instructions非空≤1024；description非空≤1024；choice label仍通用ID≤128。小批1–5属于后续执行收紧，不改变该profile。
- 只文本，禁止assets/image/box/metadata。最终wire UTF8 bytes≤65536，响应原bytes≤262144，边界包含。response cap在读/缓冲前生效，未来真实HTTP还须限制解压后字节；假transport只能证明合成边界。
- ok另需actual_model精确匹配、非空合法provider；provider缺失/非法→VERSION_UNVERIFIED，不从配置补。model_revision/calibration_revision可null，本版不要求精确值，不称已验证版本或校准。合法字符串provider也仅是结构声明。
- ok另需usage非null、input_tokens/output_tokens与cost均非null且合法；缺失/非法→USAGE_UNVERIFIED。token未知仍保留合法cost观测，不推成0/免费。返回ok不证明发送获得许可。
- 不支持任何自动重试、账本转换或真实发送动作；error envelope给调用方决定后续另审行为。

## 5. 错误与映射

`DecisionReason`精确枚举：INPUT_INVALID、INPUT_LIMIT、RESPONSE_LIMIT、RESPONSE_INVALID、DECISION_MISMATCH、MODEL_MISMATCH、VERSION_UNVERIFIED、ANSWER_REFUSED、USAGE_UNVERIFIED、TRANSPORT_UNAVAILABLE。Router disabled/denied/budget/secret等不进入本枚举，Router外层结果另审。无动态message字段；结构异常`DecisionContractError(code,field)`只允许固定schema路径（不含ID/正文/自定义键）。

本地parse/validate/encode输入失败抛INPUT_INVALID或INPUT_LIMIT，无response，不读key/预留/transport。E07假transport故障由适配层构造unavailable/TRANSPORT_UNAVAILABLE，不由纯parser伪造发送状态。无法关联请求的公共response构造拒绝DECISION_MISMATCH。

原wire到公共的优先级（费用观测独立提取，不因下列业务失败抹去）：

1. 原始超限→RESPONSE_LIMIT，零解码；UTF8/JSON/深度/重复键/非有限常量失败→RESPONSE_INVALID。
2. 原JSON根不是对象，或answers存在但为非null且非对象→RESPONSE_INVALID；除此之外的已识别字段类型错误分别归下表，不能由此级提前吞掉身份/费用/答案专用错误。未知metadata按§6忽略不外发。
3. 拒答：沿固定E07 fixture的refusal案例，answers中任何请求内题目的对象含type精确字符串`refusal`，整批ANSWER_REFUSED、answers为空；该题不要求正常主值。只识别请求内ID，未知额外ID即使type=refusal也不算拒答（进入第4级集合不匹配）。这是已审合成wire映射，不推断供应商现网拒答形状。独立费用照常保留。
4. 缺题/多题/重复题/错类型/答案值或分布不一致→DECISION_MISMATCH。
5. actual_model为合法但不同字符串→MODEL_MISMATCH；缺失/null/非法actual_model或provider→VERSION_UNVERIFIED。
6. usage不齐或非法→USAGE_UNVERIFIED；否则ok。

字段分类表（仅第3级精确refusal为正常type校验的例外；未列的未知metadata不传播；非有限JSON常量始终先在第1级拒绝）：

| wire字段 | missing/null | 错类型/非法值 | 业务级别 |
|---|---|---|---|
| answers | DECISION_MISMATCH | 非null非对象RESPONSE_INVALID；对象内缺/多题按DECISION_MISMATCH | 根容器级2或答案级4 |
| 单个answer/type/主值 | DECISION_MISMATCH | DECISION_MISMATCH，包含bool主值/未知type | 4 |
| confidence/probabilities | null表示未提供，不失败 | 非数字/非对象/非法值→DECISION_MISMATCH | 4 |
| model | VERSION_UNVERIFIED，actual_model=null | 非ID值→VERSION_UNVERIFIED并置null；合法ID不等请求→MODEL_MISMATCH | 5，先合法model不匹配，再检查缺失身份 |
| provider | VERSION_UNVERIFIED，provider=null | 非ID值→VERSION_UNVERIFIED并置null | 5 |
| model_revision/calibration_revision | null，不失败 | 非ID值→VERSION_UNVERIFIED并置null | 5 |
| usage整体 | USAGE_UNVERIFIED，usage=null | 非对象→USAGE_UNVERIFIED，usage=null | 6 |
| usage.input_tokens/output_tokens | 对应成员null且USAGE_UNVERIFIED | 非严格合法int→成员null且USAGE_UNVERIFIED | 6 |
| usage.cost | cost=null且USAGE_UNVERIFIED | JSON非数字/负数/负零/展开超限→cost=null且USAGE_UNVERIFIED | 6 |
| provider id（非本地request_id） | 忽略，不失败 | 非法时丢弃，不影响业务；不外发/不记录原值 | 无业务身份作用 |

拒答事件优先于答案字段错误，但不能越过超限/非法JSON/根容器错误。静态多错向量见error-oracles.json；产品执行仍not_run。

一个响应多错只返回优先级最先的公共原因，不返回详细值。服务对外授权失败模板与E08 REQUIRED_UNAVAILABLE/RESOURCE_UNAVAILABLE不属于本模型候选枚举；不作静默全局替换。日志不记录wire/state/问题/答案/原费用lexeme，可记合成测试case ID及固定错误码。

## 6. E07 私有wire映射与规范编码

固定来源E07上述SHA的fixture结构：顶层请求`model/state/questions`；questions是ID→spec对象，noul spec含type/instructions；choice另含label→description的criteria对象；score另含有序description数组。首版响应支持顶层`id/model/provider/answers/usage`和可选model_revision/calibration_revision；这是合成映射目标，不证明供应商实际返回稳定。id是provider request ID，只校验ID形状、不代替本地request_id、不外发；不存在则忽略。answers为ID→answer；usage三字段按§3。

wire字段缺失/null/错类型按§5分类表；可选confidence/probabilities、provider/revision和usage成员缺失映射null后再做对应profile判断。必要答案主值/type缺失为DECISION_MISMATCH。顶层/answer/usage的未知metadata在完成全原文的JSON/有界检查后忽略，不传播；所有已识别字段即使业务失败也按本稿类型处理。私有wire容错策略不能套用到公共DTO未知键规则。

`jev-wire/1`精确构造步骤：

1. 先校验公共Request及profile，再只抽取model.requested_model、state、questions；不复制其它字段。
2. 顶层插入次序**model、state、questions**。questions属性次序严格按Request.questions数组；不按ID排序。每spec插入次序**type、instructions、criteria（如适用）**。choice criteria属性严格按公共criteria数组次序，score严格按原数组次序。没有可省略的这三种字段；noul不含criteria；不发送null或默认冗余字段。
3. UTF-8，无BOM/尾换行；JSON分隔符`,`和`:`无空白，双引号；ensure_ascii=false。保留Unicode码点与原文本顺序，不NFC，不转义`/`与非ASCII，转义`"`、`\`，控制字符采用JSON标准短转义b/f/n/r/t，其余U+0001..001F用小写`\u00xx`；NUL输入已拒绝。
4. Request wire没有数值/bool/null字段（所有数值限额是本地profile，不能发送）。未来添加数值字段需要新wire版本，不偷用Python默认浮点序列化。响应数值词法遵循§1/3，不能重新编码后假装保存原词法。
5. 计最终bytes并拒绝>65536；完整不可变bytes返回E06/E07共同消费，E06不得重新json.dumps更换顺序/转义。`sha256(bytes)`仅golden/日志证据指纹，不是授权签名。

本规则是schema-aware canonical construction，刻意不使用全局sort_keys=true，因为它会重排choice/score语义和请求顺序。相同公共请求（除不发往wire的scope/purpose/refs等字段）产生同wire是有意的，wire digest不能充当完整请求绑定摘要。生产权限绑定须另含完整Context，另审。

## 7. 待实现的Python接口（提案，不创建生产文件）

所有DTO frozen dataclass；数组为tuple，对象为独立DTO/只读映射；Number=Decimal。标准库可实现，尚无导出模块冻结。E05建议未来自有`strata_memory/algorithms/decision_contracts.py`，E00负责包级导出。E07只import正式发布的接口，不提前复制本稿成为另一公共实现。

```python
parse_decision_request(payload: Mapping | str | bytes) -> DecisionRequest
validate_decision_response(request: DecisionRequest, response: DecisionResponse,
                           *, profile: Literal['generic', 'strata.jev-profile/1']) -> None
validate_jev_request(request: DecisionRequest) -> None
encode_jev_request(request: DecisionRequest) -> bytes  # validation + jev-wire/1
# E07 private adapter, not E05 core; observed_at explicit, no I/O inside parser:
parse_jev_response(request: DecisionRequest, payload: bytes,
                   *, observed_at: datetime) -> DecisionParseResult
```

同shape用户字典不是受信句柄。parse_jev_response先validate_jev_request；所有公共响应由验证构造器生成，不允许调用方直接设status=ok绕过关联/付费profile校验。validate_decision_response也重验所有nested与derived字段。通用DTO允许unknown元数据，调用者必须显式选profile，不自动从provider名选择更宽规则。

## 8. 最小审查证据和下一步

golden目录提供公共请求fixture、对应完整wire文件（无尾LF）、manifest字节数/SHA256。包含三种题、故意逆字典序的题目/choice标签、中文/换行/引号/反斜线，能检测错误排序和转义。它们是静态设计向量，不是产品parser已跑结果。生成脚本只在docs路径内生成合成材料，没有供应商HTTP或密钥。

验收oracle：每个限制±1；三题合法/顺序；重复键/ID；Number bool/float拒绝；费用指数原词法与128展开；多错优先级；provider缺失但费用合法；token缺失但费用合法；错误answers空；null不补0；不额外发送purpose/scope/refs；规范bytes与golden逐字相等；size拒绝发生在预算/key/transport之前。未来实施许可须指定E05纯DTO与E07 parser/fake各自范围，不能由本文自动放行。

需消费者确认的新精确选择：Number=Decimal且构造不收float；公共所有nullable键required；公共criteria/probability采用保序数组；generated_at为显式观测时刻；scope/refs仅结构且refs可null；私有refusal沿E07固定fixture的answer.type=refusal；schema-aware字段顺序。未确认项不是实现bug，不能为了“已经对齐”隐去。Decision/Profile冻结不等待Budget实现或后端，但费用词法不得漂移。Budget独立下一切片，Evidence再下一切片。

修订闭环：E07-DP-01已恢复固定fixture answer.type=refusal；E07-DP-02将根容器与字段级错误分开，并补missing/null/错类型和多错表。独立文档预审另要求费用副本一致性与Question ID范围明确，均已补入。golden wire未变化；不把对草稿的消费者接受冒充对最终SHA的签核。
