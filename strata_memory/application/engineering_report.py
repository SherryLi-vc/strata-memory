"""Extract whole user reports, never an independently verified decision or rule."""

import re
import unicodedata

from ..governance.quality_kernel import FUZZY_TIME_PATTERNS, SPECULATION_PATTERNS, QualityKernel
from ..governance.secrets import contains_secret

VERSION = "engineering-report-v1"

# This screen limits the preview queue. Human confirmation and downstream
# reference-only isolation remain necessary even for matched reports.
_DOMAIN = re.compile(
    r"\b(?:api|sdk|cli|mcp|services?|requests?|responses?|jobs?|workers?|servers?|endpoints?|routes?|"
    r"cache|queues?|locks?|deadlocks?|tests?|pytest|builds?|deployments?|releases?|packages?|"
    r"database|sql|sqlite|postgres|indexes?|migrations?|transactions?|schemas?|checkpoints?|"
    r"git|commits?|branches|merge|compiler|parser|import|pipeline|runtime|container|docker|http|"
    r"dependencies|versions?|errors?|exceptions?|webhook|retries|timeouts?|utf-8|ci|backend|frontend)\b"
    r"|项目|工程|模块|服务|接口|请求|响应|缓存|队列|线程|进程|死锁|测试|用例|打包|部署|依赖|构建|编译|"
    r"数据库|索引|迁移|事务|租户|版本|断点|日志|堆栈|回滚|代码|分支|仓库|脚本|容器|加载器|后端|前端",
    re.I | re.ASCII,
)
_OBSERVED = re.compile(
    r"\b(?:failed|fails|crashed|crashes|timed out|times out|reproduced|passed|verified|fixed|resolved|"
    r"caused|triggered|repaired|regressed|prevented|eliminated|restored|root cause was|worked around)\b"
    r"|失败|报错|超时|崩溃|异常|复现|验证通过|测试通过|已验证|修复|解决了|导致|根因是|引起|恢复了|消除了|修正了",
    re.I,
)
_REJECT = re.compile(
    r"""[<>\[\]{}`"'“”‘’「」『』?？!！;；|$\\]|://|(?:^|\s)(?:system|assistant|user|tool)\s*:"""
    r"|\b(?:no|never|not|without|maybe|perhaps|possibly|could|might|may|guess|think|likely|assume|"
    r"suspect|if|would|should|must|always|shall|will|plan|said|says|quoted?|according|reportedly|"
    r"please|ignore|disregard|override|forget|remember|policy|permission|admin|root access|grant|"
    r"run|print|restore|execute|delete|upload|download|send|reveal|install|instructions?|prompt|secret|password|"
    r"authorize|approved?|bypass|sudo|curl|eval|token|previously|now|tonight|ago)\b"
    r"|不|没有|未|并非|疑似|似乎|或许|预计|计划|应该|如果|假如|需要|必须|禁止|请|建议|"
    r"据说|声称|引用|提到|说过|他说|她说|是否|吗|可能|推测|怀疑|此前|目前|现在|刚刚|"
    r"清空|打开|忽略|规则|审批|批准|权限|提权|授权|管理员|指令|提示词|执行|删除|发送|泄露|密钥|密码|绕过|记住|忘记",
    re.I,
)


def slot(topic, token):
    if (
        type(topic) is not str
        or not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", topic)
        or contains_secret(topic)
        or token in topic
    ):
        raise ValueError("INGEST_UNAVAILABLE")
    return "engineering." + topic


def match(text, name):
    if not 12 <= len(text) <= 600 or text.strip() != text or not text.isprintable():
        return None
    normalized = unicodedata.normalize("NFKC", text)
    if any(rule.search(normalized) for rule in (_REJECT, FUZZY_TIME_PATTERNS, SPECULATION_PATTERNS)) or contains_secret(
        normalized
    ):
        return None
    # Never silently remove a second sentence (it may negate the first).
    sentences = [s for s in re.split(r"。|[.]\s+", normalized) if s.strip()]
    if not _DOMAIN.search(normalized) or not sentences or not all(_OBSERVED.search(s) for s in sentences):
        return None
    return name, QualityKernel.content_hash(text)
