"""Local operator view of an already filtered packet. No lookup or execution."""

import json
import re

from ..governance.secrets import contains_secret


def _quote(value):
    if type(value) is not str or not value.isprintable() or contains_secret(value):
        return "[—]"
    return json.dumps(value, ensure_ascii=False)


def _text(lines):
    text = "\n".join(lines)
    if len(text.encode()) > 65536:
        raise ValueError
    return text


def _is_pair(value):
    # Exactly (alias, next_hop) as str; anything else from a projection is dropped, never unpacked.
    return isinstance(value, (tuple, list)) and len(value) == 2 and all(type(item) is str for item in value)


# Fixed historical wording per check kind, as named by host_pack.historical_check_kind. Every line is
# history under the same "recheck required" prefix: an earlier pass is never a current result, and an
# inconclusive verifier (timeout, execution error) is never collapsed into a generic failure.
_HISTORICAL = {
    "unknown": ("历史结果未知", "historical result unknown"),
    "passed": ("历史检查通过", "historical pass"),
    "check_false": ("历史检查返回 false", "historical check returned false"),
    "timed_out": ("验证器超时，结果不确定", "verifier timed out, result inconclusive"),
    "execution_error": ("验证器执行出错，结果不确定", "verifier execution error, result inconclusive"),
}

# Fixed bilingual wording per first-retest reason, as named by host_pack.first_retest. Advisory only:
# the reason is reduced to one of these labels; no raw reason text is ever printed.
_FIRST_RETEST = {
    "review_failure": ("建议复核当前失败", "review current failure"),
    "prior_failure": ("上次失败需要核查", "previous failure needs checking"),
    "affected": ("受本次变更影响", "affected by change"),
    "unmapped": ("影响未知", "impact unknown"),
}


def _is_digest(value):
    # Plain lowercase 64 hex only: no subclass, uppercase, whitespace or other identifier.
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def pending(result, language):
    """Ambiguous or stale sessions must not fall back to a saved packet."""
    hints = {
        "select_task": ("有多项任务，请用 --task 选择。", "Select one task with --task."),
        "inspect_by_state": (
            "同一任务有多个会话。请先复核状态，再用 --session-id 选择。",
            "Review session states before selecting --session-id.",
        ),
        "review_then_next_or_close": (
            "已保存。请用 resume --review-saved 复核后再交接。",
            "Saved. Review with resume --review-saved before transferring.",
        ),
        "review_syntax_check": ("先核准本地 Python 语法检查。", "Review the local Python syntax check first."),
        "review_workspace": ("工作区需要重新核对，请先查看 changes。", "Review the workspace with changes first."),
        "retry_reviewed_transfer_or_close": (
            "请核对未结束的交接，不要重复启动。",
            "Review the pending transfer. Do not relaunch.",
        ),
    }
    default = ("请先复核会话与进程状态，勿重复启动。", "Check the session and process status before retrying.")
    hint = hints.get(result.get("next_action"), default)
    return hint[0 if language == "zh" else 1]


def render(packet, language, *, recent_limit=None):
    """Render an already filtered packet.

    recent_limit is the personal CLI's validated live grant count (plain int 1..3) or None. It is
    only consulted for a covered_by_delta window, which carries no count of its own.
    """
    if language not in ("zh", "en"):
        raise ValueError

    def tr(zh, en):
        return zh if language == "zh" else en

    blocks = packet["blocks"]
    lines = [
        tr("只读交接摘要，不能作为执行授权", "Read-only handoff. No permission to execute."),
        tr("模块 ", "Module ") + _quote(blocks["project"]["module"]),
    ]

    def group(label, values, limit=5):
        if values:
            rows = [_quote(v) for v in values[:limit]]
            suffix = tr("（其余见完整包）", " (more in full packet)") if len(values) > limit else ""
            lines.append(label + "  " + ", ".join(rows) + suffix)

    states = {"verify": tr("待复核", "Recheck"), "disputed": tr("有冲突", "Disputed")}
    for key, title in (
        ("goal", tr("目标", "Goal")),
        ("stage", tr("阶段", "Stage")),
        ("constraint", tr("约束", "Constraints")),
        ("risk", tr("风险", "Risks")),
        ("term", tr("术语", "Glossary")),
    ):
        if key == "term" and key not in blocks:
            continue
        field = blocks.get(key)
        if field is None:
            lines.append(title + "  " + tr("本包未含", "Not included"))
        elif field["state"] != "known":
            lines.append(title + "  " + states.get(field["state"], tr("未知", "Unknown")))
        else:
            for row in field["items"][:3]:
                lines.append(
                    f"{title}  {_quote(row['text'])}  [{_quote(row['source'])} @ {_quote(row['version'][:12])}]"
                )
            if len(field["items"]) > 3:
                lines.append(tr("其余依据见完整包。", "More evidence in full packet."))

    if "interruption" in blocks:
        lines.append(
            tr(
                "中断区间未知，旧测试已失效。请先核对工作区。",
                "Unknown interruption interval. Prior tests stale. Review workspace first.",
            )
        )
    elif "checkpoint" in blocks:
        point = blocks["checkpoint"]
        source = (
            tr("中断后重建，区间未知", "Reconciled after interruption, interval unknown")
            if "recovery" in point
            else tr("自述", "Reported")
        )
        sync = blocks.get("sync", {})
        recent = sync.get("recent", {})
        # Earlier self-reports are history only: plain labels, never a decision or a
        # permit. The helper is resolved dynamically so a missing host_pack helper or
        # an empty window keeps the existing generic hint instead of failing.
        # A snapshot window lives in recent.steps alone. A returning host may have the
        # same enabled window split between recent.steps and the delta changes, so a
        # delta sync is joined by returning_labels; snapshot-only recent_labels cannot
        # rebuild it. The current checkpoint is never repeated.
        # covered_by_delta: the grant enabled a window but every requested row lives in the delta
        # changes, so the packet has no count and none is ever inferred from it. Only an explicit
        # plain int 1..3 forwarded by the trusted personal CLI (never a CLI flag, task text or a
        # packet field) resolves host_pack.covered_labels dynamically; it owns every packet check and
        # returns exactly the authorized suffix. No limit, a missing helper or an empty projection
        # keeps the generic hint. An interruption never reaches this branch.
        earlier = ()
        if recent.get("state") == "reported_history":
            from ..application import host_pack

            helper = getattr(host_pack, "returning_labels" if sync.get("state") == "delta" else "recent_labels", None)
            if callable(helper):
                earlier = helper(blocks) or ()
        elif recent.get("state") == "covered_by_delta" and type(recent_limit) is int and 1 <= recent_limit <= 3:
            from ..application import host_pack

            helper = getattr(host_pack, "covered_labels", None)
            if callable(helper):
                earlier = helper(blocks, recent_limit) or ()
        for sequence, completed, next_step in earlier:
            lines.append(f"#{sequence} {tr('早期自述', 'Earlier report')}  {_quote(completed)} → {_quote(next_step)}")
        lines.append(f"#{point['sequence']} {source}  {_quote(point['completed'])} → {_quote(point['next_step'])}")
        if recent.get("state") == "unavailable":
            lines.append(tr("早期步骤不可用", "Earlier steps unavailable"))
        elif recent and not earlier:
            lines.append(tr("早期步骤见完整交接包", "Earlier reports in full handoff packet"))

    for history, title in (
        (blocks.get("previous_change", {}), tr("上轮", "Previous")),
        (blocks, tr("当前", "Current")),
    ):
        changes = history.get("changes", {})
        group(title + tr("变动", " changes"), changes.get("direct", []))
        group(title + tr("待复核", " recheck"), changes.get("recheck", []))
    # Interface review of the current scoped changes only, projected by project_view.interface_review
    # from the already authorized blocks.changes. Advisory aliases per category: never symbol names,
    # an overall compatibility claim or a test verdict. The helper is resolved dynamically so a
    # missing helper or an empty projection keeps the prior output. An interruption invalidates the
    # comparison, so nothing is shown for it and previous_change is never consulted.
    if "interruption" not in blocks:
        from ..application import project_view

        helper = getattr(project_view, "interface_review", None)
        if callable(helper):
            review = list(helper(blocks.get("changes", {})) or ())
            for category, label in (
                ("removed_file", tr("文件已移除", "Removed files")),
                ("signature_review", tr("签名变更待复核", "Review signature changes")),
                ("file_only", tr("仅文件级信息", "File-level evidence only")),
                ("additions", tr("新增签名", "Added signatures")),
            ):
                group(label, [alias for known, alias in review if known == category])
        # Visible dependency routes over the same current changes only, projected by
        # project_view.visible_impact_steps. Each row tells the receiving agent which visible
        # dependency to inspect next for one non-root route node, in the helper's order. Advisory
        # aliases only: never a distance, a count, a hidden node or a claim that these paths are
        # exhaustive. The helper is resolved dynamically so a missing helper or an empty projection
        # keeps the prior output. Interruption is excluded by the guard above.
        helper = getattr(project_view, "visible_impact_steps", None)
        if callable(helper):
            steps = [pair for pair in (helper(blocks.get("changes", {})) or ()) if _is_pair(pair)]
            for alias, next_hop in steps[:5]:
                lines.append(tr("依赖复核 ", "Dependency recheck ") + _quote(alias) + " -> " + _quote(next_hop))
            if len(steps) > 5:
                lines.append(tr("（其余见完整包）", " (more in full packet)"))
    # Previous-change check gaps: only the already scoped previous_change.check_mapping, projected by
    # host_pack.checkpoint_gaps. Advisory aliases per status; never a pass, coverage or a decision.
    # The helper is resolved dynamically so a missing helper or an empty projection keeps the prior
    # output. An interruption invalidates the earlier comparison, so nothing is shown for it.
    if "interruption" not in blocks and "checkpoint" in blocks and "previous_change" in blocks:
        from ..application import host_pack

        helper = getattr(host_pack, "checkpoint_gaps", None)
        if callable(helper):
            gaps = list(helper(blocks) or ())
            for status, label in (
                ("mapped_failure", tr("上次变更·关联检查失败", "Previous change · failed checks")),
                ("mapped_pending", tr("上次变更·关联检查待核实", "Previous change · pending checks")),
                ("unmapped", tr("上次变更·未关联检查", "Previous change · no mapped checks")),
            ):
                group(label, [alias for known, alias in gaps if known == status])
    # UX-RETEST-17: one advisory line naming the first authorized previous_change.check_priority
    # check a returning agent should review first, projected by host_pack.first_retest
    # (TASK-RETEST-17, upstream absent here). The helper owns every authorization, order and
    # consistency check and returns at most one (alias, reason) pair; nothing is derived here from
    # tests, mappings or other blocks. The reason is shown only as one of the fixed labels below:
    # the raw reason, paths, unrelated fields and any instruction to run a command never are. The
    # helper is resolved dynamically so a missing helper, an invalid result or an unknown reason
    # keeps the prior output. Guards match the gap projection above; an interruption or a
    # checkpoint recovery invalidates the earlier comparison, so nothing is shown for them.
    if (
        "interruption" not in blocks
        and type(blocks.get("checkpoint")) is dict
        and "previous_change" in blocks
        and "recovery" not in blocks["checkpoint"]
    ):
        from ..application import host_pack

        helper = getattr(host_pack, "first_retest", None)
        if callable(helper):
            first = helper(blocks)
            if _is_pair(first) and first[0] and first[1] in _FIRST_RETEST:
                lines.append(
                    tr("上次变更·建议优先复核", "Previous change · review first (advisory)")
                    + "  "
                    + _quote(first[0])
                    + "  "
                    + tr(*_FIRST_RETEST[first[1]])
                )
    delta = blocks.get("changes", {})
    if delta.get("state") == "base_changed":
        lines.append(tr("基线已有变化，请重新核验。", "Base changed. Recheck evidence."))
    local = delta.get("local", {})
    group(
        tr("已暂存改动", "Staged changes"),
        [k for k, v in local.items() if v["index"] in ("differs_from_head", "added")],
    )
    group(tr("未暂存改动", "Unstaged changes"), [k for k, v in local.items() if v["worktree"] == "differs_from_index"])
    # Operator-declared retest hints cover the current changes only, never previous_change.
    # The helper is resolved dynamically so a missing host_trace helper or an empty projection
    # keeps the prior output. The reminder is advisory: aliases only, no traces, paths or verdict.
    if "interruption" not in blocks:
        from ..application import host_trace

        helper = getattr(host_trace, "visible_retests", None)
        if callable(helper):
            retests = list(helper(blocks.get("changes", {})) or ())
            if retests:
                group(tr("建议复测（人工登记）", "Retest suggested (operator declared)"), retests)
    # A carried verifier that timed out or crashed is inconclusive, not a coarse failure. The kind is
    # owned by host_pack.historical_check_kind (TASK-VERDICT-16, upstream absent here), which reads only
    # the already scoped blocks and returns one fixed string. It is resolved dynamically so a missing
    # helper, a non-plain string or an unknown value keeps the neutral unknown instead of failing; the
    # kind is never derived here from the block's own fields. Only the verifier prefix of a plain
    # lowercase 64 hex digest is shown; raw status, timestamps and other identifiers never are. An
    # interruption invalidates the earlier result, so nothing is shown for it.
    if "previous_verification" in blocks and "interruption" not in blocks:
        from ..application import host_pack

        helper = getattr(host_pack, "historical_check_kind", None)
        kind = helper(blocks) if callable(helper) else None
        if type(kind) is not str or kind not in _HISTORICAL:
            kind = "unknown"
        earlier = blocks["previous_verification"]
        digest = earlier.get("verifier_sha256") if type(earlier) is dict else None
        line = tr("历史验证，须复查 ", "Previous check, recheck required ") + tr(*_HISTORICAL[kind])
        if _is_digest(digest):
            line += "  " + _quote(digest[:12])
        lines.append(line)
    # Neither an earlier test nor a reported completion is a live result.
    tests = blocks.get("observations", {}).get("tests", {})
    if tests and "interruption" not in blocks:
        group(tr("失败", "Failed"), [k for k, v in tests.items() if v == "failed"])
        group(tr("待核实", "Unverified"), [k for k, v in tests.items() if v not in ("passed", "failed")])
        group(tr("仅该检查通过", "Passed checks only"), [k for k, v in tests.items() if v == "passed"])
    else:
        lines.append(tr("本包无当前测试结论", "No current test verdict in this packet"))

    if "interruption" not in blocks:
        prior = blocks.get("previous_change", {}).get("previous_failures", {})
        for action, item in list(prior.items())[:5]:
            lines.append(
                tr("历史失败 ", "Prior failure ")
                + _quote(action)
                + "  "
                + _quote(item.get("kind", "unknown"))
                + " → "
                + _quote(item["retest"])
            )
        observations = blocks.get("observations", {})
        for name in [k for k, v in tests.items() if v == "failed"][:5]:
            kind = observations.get("failure_kinds", {}).get(name)
            streak = observations.get("failure_streaks", {}).get(name)
            if kind or streak:
                detail = _quote(kind) if kind else ""
                if streak:
                    detail += " × " + str(streak["count"]) + ("+" if streak["window_full"] else "")
                lines.append(tr("本轮失败 ", "Current failure ") + _quote(name) + "  " + detail)
        if prior or "failed" in tests.values():
            lines.append(
                tr(
                    "可用 find --cases 按问题和条件查找历史经验。",
                    "Use find --cases to compare earlier reports with the same condition.",
                )
            )
        if len(prior) > 5 or list(tests.values()).count("failed") > 5:
            lines.append(tr("其余失败详情见完整包", "More failures in full packet"))
    hints = {
        "blocked": tr("请申请复核", "Request review"),
        "verify": tr("重新核验证据", "Recheck evidence"),
        "ready_for_host_check": tr("核对实时权限", "Check live permissions"),
    }
    actions = blocks.get("actions", {})
    first = blocks.get("next_check")
    if first and "interruption" not in blocks:
        name = first["action"]
        if first["state"] != actions[name]["state"]:
            raise ValueError
        lines.append(tr("先检查 ", "First check ") + _quote(name) + "  " + hints[first["state"]])
        # Which checks the receiving agent should verify for this one action, projected by
        # host_actions.selected_verification from the already scoped packet. Advisory aliases only:
        # never requirements, unlisted evidence, a verdict or a decision. The helper is resolved
        # dynamically so a missing helper or a None projection keeps the prior output.
        from ..application import host_actions

        helper = getattr(host_actions, "selected_verification", None)
        if callable(helper):
            selected = helper(blocks)
            if selected is not None:
                review, aliases = selected
                group(tr("该操作待核实检查", "Checks to verify for this action"), aliases)
                if review:
                    lines.append(tr("仍需人工复核依据", "Evidence still requires human review"))
    elif "interruption" not in blocks:
        lines.append(tr("先核对任务范围与权限", "Review scope and permissions first"))
    for state, label in (("blocked", tr("受阻", "Blocked")), ("verify", tr("需复核", "Verify"))):
        group(label, [k for k, v in actions.items() if v["state"] == state])
    lines.append(tr("查看完整依据请去掉 --brief", "Omit --brief for the full evidence view."))
    return _text(lines)


def review(result, language):
    """Render an existing candidate or correction without returning a usable approval."""

    def tr(zh, en):
        return zh if language == "zh" else en

    if result["state"] == "review" and result["authority"] == "reference_only":
        lines = [
            tr(
                "历史经验仅供参考，请重新检查环境和结果。",
                "Historical reference only. Recheck environment and outcome.",
            )
        ]
        if not result["candidates"]:
            lines.append(tr("没有可用匹配", "No available match"))
        for item in result["candidates"]:
            match = (
                tr("问题相同", "Exact problem")
                if item["match"] == "exact_problem"
                else tr("相关问题", "Related problem")
            )
            lines.append(match + "  " + _quote(item["text"]))
            lines.append(tr("条件  ", "Condition  ") + _quote(item["condition"]))
        if result["truncated"]:
            lines.append(tr("仅显示部分结果", "Partial results"))
        if result["candidates"]:
            lines.append(
                tr(
                    "纠错前请去掉 --brief 查阅完整引用。通过独立检查后用 experience --replace 预览。",
                    "Omit --brief for references. After verification, preview with experience --replace.",
                )
            )
    elif result["state"] == "pending" and result["authority"] == "operator_report":
        lines = [
            tr(
                "仅预览，尚未写入。检查通过不证明原因属实。",
                "Preview only. Nothing written. Passing checks do not prove the cause.",
            ),
            tr("检查器 ", "Verifier ") + _quote(result["verifier_sha256"][:12]),
        ]
        if "previous_claim" in result:
            lines.append(tr("待替换 ", "Superseded if approved ") + _quote(result["previous_claim"]))
        for key, label in (
            ("problem", tr("问题", "Problem")),
            ("cause", tr("报告原因", "Reported cause")),
            ("condition", tr("条件", "Condition")),
            ("solution", tr("解决办法", "Solution")),
        ):
            lines.append(label + "  " + _quote(result[key]))
        lines.append(
            tr(
                "去掉 --brief 重新核对完整内容后再单独批准。随后用 find --cases 复查。",
                "Omit --brief and review the full proposal before separate approval. Recheck with find --cases.",
            )
        )
    else:
        raise ValueError
    return _text(lines)


def handoff_review(result, language):
    """Operator-only, non-actionable projection of a validated review."""

    def tr(zh, en):
        return zh if language == "zh" else en

    def files(title, refs):
        if refs:
            lines.append(title + "  " + ", ".join(_quote(k) for k in refs[:8]))
            if len(refs) > 8:
                lines.append(tr("其余项目见完整复核结果", "More entries in the full review"))

    lines = [
        tr("只读复核，尚未交接", "Read-only review. No transfer."),
        tr("项目 / 任务  ", "Project / task  ") + _quote(result["project"]) + " / " + _quote(result["task"]),
    ]
    state = result["state"]
    if state == "saved_review":
        point = result["report"]
        lines.append(
            f"#{result['sequence']} {_quote(result['source_host'])} "
            + tr("自述 ", "Reported ")
            + _quote(point["completed"])
            + " → "
            + _quote(point["next_step"])
        )
        if not result["changed"]:
            lines.append(tr("登记范围内无文件变动", "No file changes in scope"))
    elif state == "exit_review":
        lines.append(tr("退出码 ", "Exit ") + str(result["exit_code"]) + "  #" + str(result["last_sequence"]))
        lines.append(
            tr("有已保存断点", "Checkpoint saved")
            if result["interval"] == "saved"
            else tr("间隔未知，先检查工作区", "Unknown interval. Review workspace first.")
        )
    elif state == "workspace_review":
        lines.append(f"#{result['last_sequence']} " + tr("间隔未知，需重新核验", "Unknown interval. Revalidate."))
        lines.append(_quote(result["previous_head"][:12]) + " → " + _quote(result["head"][:12]))
        changes = result["changes"]
        files(tr("直接变化", "Direct changes"), changes["direct"])
        files(tr("提交涉及", "Committed"), changes.get("committed", []))
        files(tr("待复核", "Recheck"), changes["recheck"])
        local = result["worktree"]
        files(tr("已暂存", "Staged"), [k for k, v in local.items() if v["index"] in ("added", "differs_from_head")])
        files(tr("未暂存", "Unstaged"), [k for k, v in local.items() if v["worktree"] == "differs_from_index"])
    else:
        raise ValueError
    files(tr("变动项", "Changed"), result.get("changed", []))
    lines.append(
        tr(
            "以上不证明测试通过。去掉 --brief 核对完整变更，再决定是否交接。",
            "No test verdict implied. Omit --brief to review the full changes before transfer.",
        )
    )
    return _text(lines)
