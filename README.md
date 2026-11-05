# LangGraph Code Review

参考 Anthropic 公开经验，逐步构建面向 C++ 的代码评审工作流。

参考文章：[How the Claude Code team does code review](https://claude.dev/blog/solving-code-review-at-anthropic/)。本项目是独立实现，不代表 Anthropic 内部源码或技术栈。

**项目目标、阶段总览、验收清单与当前下一步：见 [项目路线图](docs/ROADMAP.md)。** 阶段进度统一维护在那里。

## 当前进度：阶段一第 4 步，候选结构与离线校验

第 3 步的 17 项测试已通过用户服务器验证（1.196 秒）。第 4 步新增候选类型、校验器及 9 项本地离线测试，服务器待反馈；模型调用尚未实现，细节见 [单路审查契约](docs/REVIEW_CONTRACT.md)。

当前已实现：本地仓库校验、固定 base/head 完整提交哈希、读取两棵提交树之间的差异、列出变更文件、生成输入 JSON。工作区与暂存区的未提交修改不参与比较。

新增 `--with-context`：在上述输入上补充变更文件的 base/head 全文，以及 head 提交中的根目录 REVIEW.md。默认不加此参数时保持第 1 步输出。

新增 `--graph`：由真实 LangGraph 图调度已有的输入准备与上下文收集。当前尚未实现：跨文件调用关系检索、模型调用、独立复核、评审报告、人工审批和 PR 集成。`prepared` / `context_ready` 只表示材料读取成功，不表示评审通过。

## 阅读顺序

1. `code_review/git_input.py`：先读 `prepare_review`，关注版本解析、差异读取、返回字段，再读 `resolve_commit` 和 `run_git`。
2. `code_review/context.py`：先读 `collect_context`，再读 `read_committed_text`；重点理解固定哈希、blob 和 head 规则。
3. `code_review/graph.py`：先读 `build_graph`，再读 `prepare_node`、`route_after_prepare`、`context_node`；理解条件路由及返回部分更新。
4. `code_review/__main__.py`：比较 `--with-context` 直接调用与 `--graph` 图调度。
5. `demo_fixture.py`：看三个受控变更及其版本标签。
6. `tests/`：看工作区隔离、规则版本、失败输入及图路由如何验证。

`ReviewInput` 是输入材料的类型说明，还不是完整图 State；TypedDict 不自动做运行时校验。

## Ubuntu 运行

需要 Git、Python 3.10 或更高版本。前两步只有标准库，无需 pip 安装或模型密钥。

本节前两步仍可只用标准库运行。当前全套有 26 项测试（原 17 项加候选校验 9 项）；未装 LangGraph 时，21 项非图测试执行、5 项图测试显示 skipped，这不代表图测试通过。执行图测试请使用下方的项目虚拟环境。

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

第 2 步最初交付时有 12 项测试；当前全套数量见上文。输出新增：

- `source_context`：每个变更文件的 `path`、`base_content`、`head_content`。新增文件旧内容为 null，删除文件新内容为 null。
- `review_rules`：来自 head 的 REVIEW.md，附 head 提交哈希。本次新增或修改规则立即用于本轮审查；需要保留的旧规则应保留在 head 文件中。规则变更本身也会作为变更证据读取。
- `coverage: changed_files_only`：目前只补齐变更文件全文，尚未收集其他被调用文件，不表示全仓库审查。
- `status: context_ready`：材料就绪，还没有模型结论。

上下文目前支持 C++ 后缀 `.cpp/.cc/.cxx/.h/.hpp/.hxx` 和根目录 REVIEW.md。head 必须有该规则文件；缺失时明确失败，不自动回退到 base。其他变更文件、二进制、链接/子模块或大小超限均明确失败，不静默跳过。单个文件读取前检查不超过 96 KiB，源码与规则总计不超过 512 KiB；这不是模型 token 预算，模型接入时另行控制。源码和规则作为数据读取，绝不执行仓库代码。

Windows 可用 Python 可执行文件替换命令中的 `python3`，在项目根目录执行。

## 第 3 步：项目虚拟环境与图运行

本项目使用自己的 `.venv`，不改之前学习项目的环境。LangGraph 直接依赖固定为此前课程使用的 1.2.19；requirements.txt 尚不是包含全部传递依赖的完整锁文件。

```bash
cd /home/py/langgraph-code-review
git pull
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m code_review --repo data/demo_repo --base base --head buggy --intent "检查边界判断的修改" --graph
```

`.venv` 首次创建即可，之后复用。若系统提示 venv/ensurepip 缺失，Ubuntu 可安装 `python3-venv` 后重试。此步需要联网安装依赖，但不需要模型密钥，也不调用模型。

图结构：

```text
START → prepare_review ── 有变更 → collect_context → END
                      └─ 无差异 ─────────────────→ END
```

- 有变更时输出与直接收集材料一致，`status=context_ready`，规则哈希等于 head_sha。
- 将 `--head buggy` 改成 `--head base`，应返回 `no_changes`，不进入收集节点，coverage 为 not_collected。
- 非法提交、缺少规则等失败抛给调用方，命令非零退出，不展示成评审通过。
- 本节最初验证时有 17 项测试；当前安装依赖后全套有 26 项，应无 skipped。图测试通过真实 updates 事件检查节点顺序、部分更新和跳过路径。
- 本步没有模拟审查答案，没有模型、检查点或持久记忆；只验证真实图的材料传递和调度。

API 依据：[LangGraph Graph API](https://github.com/langchain-ai/docs/blob/main/src/oss/langgraph/graph-api.mdx)。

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

## 第 4 步第一部分：候选校验（离线）

重点阅读 `code_review/findings.py`：先读 `validate_response`，再读 `candidate_errors`。所有函数末尾有中文说明。校验器目前独立运行，`--graph` 仍然只有两个材料收集节点。

复用已有虚拟环境和样例，无需安装新依赖：

```bash
cd /home/py/langgraph-code-review
git pull
.venv/bin/python -m unittest discover -s tests -p test_findings.py -v
.venv/bin/python demo_validation.py
```

预期 9 项新测试通过，演示依次输出 `validated`、`validated`、`incomplete`、`invalid_output`。演示输入是人工响应，不是模型结果。有效候选仍带 `verification_status: unverified`。

`raw_response` 保存原文，`candidate_findings` 保存已解析的原始候选，`findings` 保存通过定位校验的子集，`validation_errors` 记录被拒原因。输出错误不能变成“无问题”，部分通过不能变成完整成功。尚未检查推理真实性，也未生成评审报告。
