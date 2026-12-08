# 对齐执行记录：按做法 1 合并 origin/main（包版本 2.2.1）

- 文档状态：**执行记录，待审。** 本稿只记录已经发生的对齐动作与只读复核结果。对齐本身**仍不授权随后编码**，也不把需求稿或设计稿里尚未拍板的产品待定点写成已经拍板。
- 时间：2026-11-12 16:10（Asia/Shanghai）落档。对齐提交的 CommitDate 为 2026-11-12 16:06:26 +0800（Asia/Shanghai）。
- 拟稿角色：Requirement Agent（只写文档，不编码，不再次 merge / rebase / reset / push）。
- 依据：[`2026-11-12-红蓝军-第4节对齐实施办法-讨论与决策记录-草稿.md`](2026-11-12-红蓝军-第4节对齐实施办法-讨论与决策记录-草稿.md)（落定提交 `e089804d6b95308d9bb50f05c5416fa56f40bfe4`，采用做法 1）；交叉验证报告仍在仓外未跟踪路径 `/workspace/repos/strata-memory/doc-review/2026-11-12-红蓝军-对齐实施办法-ClaudeCode交叉验证.md`（不得加入版本库）。
- 仓库：`/workspace/repos/strata-memory`。本稿不访问、不改 Mini 上的 `~/src/strata-memory`。

---

## 1. 已执行的动作

已按审过的决策记录（做法 1）把公开 `origin/main` merge 进本工作副本，以保留本机文档提交全名。

| 项 | 值 |
| --- | --- |
| 合并提交全名 | `3c39e43ad9b490f7ecef496e75bf04c8d42dfcc8` |
| 第一亲（本机文档侧） | `e089804d6b95308d9bb50f05c5416fa56f40bfe4` |
| 第二亲（公开 tip） | `8fc104d883d93a878ae28a686e3de7bb93c0cb9c` |
| 结果树 | `c26c2ef785c8ba8833382781a05e42078ec249b1` |
| 说明 | `merge: 对齐到 origin/main 8fc104d（包版本 2.2.1）` |
| CommitDate | 2026-11-12 16:06:26 +0800（Asia/Shanghai） |
| 作者 | Vincy Zhang `<[personal-email-redacted]>` |

落档前只读复核（未再执行 merge / rebase / cherry-pick / reset / push）：

1. `HEAD`、双亲、结果树、说明与上表一致。用 `git merge-tree --write-tree` 对两个亲提交重算，得到的树仍是 `c26c2ef785c8ba8833382781a05e42078ec249b1`，与合并提交的树一致。该命令只在对象库中算出结果树，不改引用或工作树。
2. 下列全名都是新 `HEAD` 的祖先：`41b61b40da290a138948e020548d5c60ddb3a52d`、`48f705eff1ab91e0fc4a553b25070e529ca09f38`、`01ae05973ef52cd998aa5abed31720d2f5ed0aa0`、`2e1316076ac7d6510cdff6d7290f841f6d2bd412`、`a6f37aadb7c4390722df5134e7c65e6f715605ec`、`5418671b9ae4820c341d251a4dce1c2765b4821a`、`e089804d6b95308d9bb50f05c5416fa56f40bfe4`，以及 `8fc104d883d93a878ae28a686e3de7bb93c0cb9c`。不得用合并提交全名顶替这七笔本机文档提交全名。
3. `git rev-list --left-right --count HEAD...origin/main` 在合并提交当时为 **ahead 8 / behind 0**。八笔是上述七笔文档提交加上本合并提交。该计数是合并提交 `3c39e43ad9b490f7ecef496e75bf04c8d42dfcc8` 为 HEAD 时的结果。本执行记录所在提交 `5de6e4f47e34b85cb0c1d2444d7ffcb7460bcecc` 落档后为 ahead 9 / behind 0。未 push。
4. 本树 `pyproject.toml` 现为 `version = "2.2.1"`。`strata_memory/pipeline/forget.py`、`strata_memory/pipeline/export_json.py`、`strata_memory/storage/sqlite_vectors.py` **现已在树中**；`strata_memory/storage/chroma.py` **已不在**。这些在对齐后才成立，不是对齐前本树已有。
5. 工作区仅 `doc-review/` 未跟踪；已跟踪文件与 `HEAD` 一致。本地 `git tag -l` 仍为空；2.2.1 仍是包版本，不是本机可见的 Git 标签。
6. 未改 `strata_memory/` 或测试，未安装依赖，未跑测试套件。

---

## 2. 仍然有效的约束

1. **对齐本身不授权随后编码。** t951u 授权稿第 3.1 节的流程仍须走完：若需求或设计假设已有出入，须先改文档并送审通过后才能编码。本执行记录与同期需求/设计复核稿送审，不等于已经可以改代码。
2. 不得把 `forget_memory`、`export_memories`、SQLite 向量层、Chroma 移除等写成「对齐前本树已有」。
3. 指针强制范围、表结构假设甲/乙、带指针决策的 TTL、自动近重复 supersede、铁律现稿增补是否作为本改法输入、指针过期时的召回策略，**仍未拍板**。那些要等本复查稿审过后再组织红蓝军，本稿不预写结论。
4. 不 push，除非另有明确派单。

---

## 3. 需求与设计复核的入口

对照现树（包版本 2.2.1）的重核写在：

- [`../需求/2026-11-12-记忆与文档依据对齐.md`](../需求/2026-11-12-记忆与文档依据对齐.md) 第 3.7 节
- [`../设计/2026-11-12-记忆指向文档与版本的改法.md`](../设计/2026-11-12-记忆指向文档与版本的改法.md) 第 4.3 节及文首复核说明

---
