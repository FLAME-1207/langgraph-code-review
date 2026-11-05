# 项目协作约定

- 使用简体中文，按用户要求逐步实现并解释，区分设计、已实现、本地验证和服务器验证。
- 总体目标、阶段状态、验收清单和下一步统一维护在 `docs/ROADMAP.md`；每次代码交付或收到用户服务器运行结果后同步更新相关状态。README 提供入口，不把尚未实测的项目标成已验证。
- 每个函数定义结束后添加简体中文注释，写明函数名和功能，包括 Python 函数及测试方法；函数内 docstring 可以保留，但不替代末尾注释。
- Python 的末尾说明使用与 def 相同的缩进，例如 `# collect_context：收集固定提交中的源码和评审规则。`；C++ 使用函数结束花括号后的 `// 函数名：功能说明`。
- 自行定义的类实例成员变量以 `_` 开头；TypedDict 字段属于业务数据键，保持既定 State/JSON 字段名。
- 沿用本地 Git + Gitee + 用户手动在服务器运行的流程，当前分支 master；不直接 SSH 操作。
- Gitee：https://gitee.com/FLAME-1207/langgraph-code-review.git 。服务器目录：`/home/py/langgraph-code-review`。
- 用户于 2026-11-05 指定：评审采用固定 head 提交中的 REVIEW.md，本次规则新增/修改立即生效；需要继续保留的规则由作者保留在 head 中。输出记录 head 哈希，规则缺失明确失败，不自动退回 base。
