# LangGraph Code Review

参考 Anthropic 公开经验，逐步构建面向 C++ 的代码评审工作流。

参考文章：[How the Claude Code team does code review](https://claude.dev/blog/solving-code-review-at-anthropic/)。本项目是独立实现，不代表 Anthropic 内部源码或技术栈。

**项目目标、阶段总览、验收清单与当前下一步：见 [项目路线图](docs/ROADMAP.md)。** 阶段进度统一维护在那里。

## 当前进度：阶段一第 2 步，收集固定版本上下文

第 1 步已通过用户服务器验证；第 2 步已实现并通过本地 12 项测试，服务器验证待反馈。

当前已实现：本地仓库校验、固定 base/head 完整提交哈希、读取两棵提交树之间的差异、列出变更文件、生成输入 JSON。工作区与暂存区的未提交修改不参与比较。

新增 `--with-context`：在上述输入上补充变更文件的 base/head 全文，以及 head 提交中的根目录 REVIEW.md。默认不加此参数时保持第 1 步输出。

当前尚未实现：跨文件调用关系检索、模型调用、LangGraph 图、独立复核、评审报告、人工审批和 PR 集成。`prepared` / `context_ready` 只表示材料读取成功，不表示评审通过。

## 阅读顺序

1. `code_review/git_input.py`：先读 `prepare_review`，关注版本解析、差异读取、返回字段，再读 `resolve_commit` 和 `run_git`。
2. `code_review/context.py`：先读 `collect_context`，再读 `read_committed_text`；重点理解固定哈希、blob 和 head 规则。
3. `code_review/__main__.py`：看参数如何控制两步普通函数的顺序调用。当前还没有 LangGraph 调度。
4. `demo_fixture.py`：看三个受控变更及其版本标签。
5. `tests/`：看工作区隔离、修复、干净变更、规则版本和失败输入如何验证。

`ReviewInput` 是输入材料的类型说明，还不是完整图 State；TypedDict 不自动做运行时校验。

## Ubuntu 运行

需要 Git、Python 3.10 或更高版本。本步只有标准库，无需 pip 安装或模型密钥。

```bash
git clone https://gitee.com/FLAME-1207/langgraph-code-review.git
cd langgraph-code-review
python3 -m unittest discover -s tests -v
python3 demo_fixture.py
python3 -m code_review --repo data/demo_repo --base base --head buggy --intent "检查边界判断的修改"
```

预期：测试通过；最后命令输出 `status: prepared`、两个完整提交哈希、一个变更文件 `read_value.cpp`，diff 中显示 `>=` 变成 `>`。这是输入读取验证，尚无模型发现缺陷。

继续观察另外两种变更：

```bash
python3 -m code_review --repo data/demo_repo --base buggy --head fixed --intent "修复边界判断"
python3 -m code_review --repo data/demo_repo --base fixed --head clean --intent "改善注释"
python3 -m code_review --repo data/demo_repo --base base --head base --intent "检查无差异情况"
```

最后一条应返回 `no_changes`。`demo_fixture.py` 仅首次运行；再次运行会提示目录已存在并退出，保留内容。以后更新本项目执行 `git pull`，不必重新创建样例。

## 第 2 步：已有样例直接复用

```bash
git pull
python3 -m unittest discover -s tests -v
python3 -m code_review --repo data/demo_repo --base base --head buggy --intent "检查边界判断的修改" --with-context
```

预期 12 项测试通过，输出新增：

- `source_context`：每个变更文件的 `path`、`base_content`、`head_content`。新增文件旧内容为 null，删除文件新内容为 null。
- `review_rules`：来自 head 的 REVIEW.md，附 head 提交哈希。本次新增或修改规则立即用于本轮审查；需要保留的旧规则应保留在 head 文件中。规则变更本身也会作为变更证据读取。
- `coverage: changed_files_only`：目前只补齐变更文件全文，尚未收集其他被调用文件，不表示全仓库审查。
- `status: context_ready`：材料就绪，还没有模型结论。

上下文目前支持 C++ 后缀 `.cpp/.cc/.cxx/.h/.hpp/.hxx` 和根目录 REVIEW.md。head 必须有该规则文件；缺失时明确失败，不自动回退到 base。其他变更文件、二进制、链接/子模块或大小超限均明确失败，不静默跳过。单个文件读取前检查不超过 96 KiB，源码与规则总计不超过 512 KiB；这不是模型 token 预算，模型接入时另行控制。源码和规则作为数据读取，绝不执行仓库代码。

Windows 可用 Python 可执行文件替换命令中的 `python3`，在项目根目录执行。

## 样例说明与范围

- `base→buggy`：边界检查从 `>=` 改成 `>`，当 index == size 时越界，行为未定义，不保证每次崩溃。
- `buggy→fixed`：恢复正确边界检查。
- `fixed→clean`：只修改函数说明注释。
- 样例仓库只含接口约定，不含上述评测答案；未来模型不读取此 README 中的答案。
- 样例不会自动编译或执行 C++；当前测试验证真实 Git 行为，不验证 ASAN 或真实模型质量。
- 第一版针对自有、小型、UTF-8 仓库，变更文件最多 20 个，每次 Git 输出读取后校验不超过 2 MiB，超限明确失败。暂不作 PR merge-base 比较。
- 当前差异可能包含删除、重命名（表示为删除+新增）或二进制标记；只是材料收集，不宣称已经覆盖这些文件的语义审查。下一步收集上下文时明确支持范围。
- `data/` 与未来的 `reports/` 均忽略；密钥不要写入源码或提交。

## 后续路线

各阶段目标、完成标准与状态统一见 [项目路线图](docs/ROADMAP.md)，随实际交付和验证结果更新。
