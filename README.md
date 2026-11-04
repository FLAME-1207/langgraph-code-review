# LangGraph Code Review

参考 Anthropic 公开经验，逐步构建面向 C++ 的代码评审工作流。

参考文章：[How the Claude Code team does code review](https://claude.dev/blog/solving-code-review-at-anthropic/)。本项目是独立实现，不代表 Anthropic 内部源码或技术栈。

## 当前进度：第 1 步，准备 Git 输入

当前已实现：本地仓库校验、固定 base/head 完整提交哈希、读取两棵提交树之间的差异、列出变更文件、生成输入 JSON。工作区与暂存区的未提交修改不参与比较。

当前尚未实现：完整源码/规则上下文收集、模型调用、LangGraph 图、独立复核、评审报告、人工审批和 PR 集成。输出的 `prepared` 只表示输入读取成功，不表示评审通过。

## 阅读顺序

1. `code_review/git_input.py`：先读 `prepare_review`，关注版本解析、差异读取、返回字段，再读 `resolve_commit` 和 `run_git`。
2. `code_review/__main__.py`：看终端参数如何传入 `prepare_review`，以及结果怎样输出。
3. `demo_fixture.py`：看三个受控变更及其版本标签。
4. `tests/test_git_input.py`：看工作区隔离、修复、干净变更和失败输入如何验证。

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

固定版本源码与规则 → 单路模型审查和报告 → 并行审查与独立复核 → 人工处理、检查点和增量复审 → PR/CI 集成与固定数据集评估。
