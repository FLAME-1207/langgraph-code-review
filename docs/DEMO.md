# 面试演示与简历描述

**LangGraph + Gitee C++ 代码评审系统**。用 LangGraph 编排多 Agent 评审、独立复核和增量复审。Gitee Webhook 触发固定提交上的 CI 和评审。人工确认之后，模型修复候选，程序测试并复查修复，再按审批和检查结果执行合并。

## 4 分钟演示

| 用时 | 展示 | 讲什么 |
| --- | --- | --- |
| 30 秒 | 下方架构图 | 两组 Agent 分别发现和复核问题。Git 哈希记录评审、测试和审批各自对应的版本 |
| 60 秒 | `./reviewctl pr 4` 的几行摘要或 PR #4 的检查与评论 | 推送触发 Webhook，自动运行契约测试并发布 Check Run，再运行评审并回写结果 |
| 90 秒 | PR #5 的修复记录和合并提交 | 人工确认三条候选后，自动修复三次，保留两份补丁。程序在新提交上复查旧问题，再验证并合入目标分支 |
| 60 秒 | 下面的实验表 | 这批样例中，独立复核确认了同样的两个缺陷，代价是更多请求和重复报告 |

```mermaid
flowchart TD
    A["Gitee PR 更新"] --> B["Webhook 校验并入队"]
    B --> C["固定源提交并发布 CI"]
    C --> D["LangGraph 并行发现 → 独立投票"]
    D --> E["评审报告与 PR 评论"]
    E --> F["人工确认待修候选"]
    F --> G["生成补丁 → 测试 → 增量复审"]
    G --> H["通过后推送修复提交"]
    H --> A
    E --> I["版本审批和合并预检"]
    I --> J["执行合并并核对实际文件树"]
```

安全评审可作为单独分支启用，其未关闭问题可阻塞门禁。Webhook 负责 CI、评审和评论。修复通过带人工确认的 `--auto-repair` 启动，合并通过 `--execute-merge` 启动。

## 现场复现

在 Ubuntu 项目目录中，依照 [常用命令](../README.md#ubuntu-常用命令) 完成一次 `./reviewctl setup`。用仍开放的 PR #4 演示简明输出。在已有运行的摘要里打开 `review.md` 查看详细证据。

```bash
./reviewctl pr 4
```

现场只看测试门禁时，可以用以下两条固定样例命令。首次运行若没有 `data/contract_repo`，先在项目根目录运行 `.venv/bin/python contract_fixture.py`。测试需要 `g++`。

```bash
.venv/bin/python -m code_review --repo data/contract_repo --head plain-head --run-checks contract
.venv/bin/python -m code_review --repo data/contract_repo --head guarded-head --run-checks contract
```

`plain-head` 构建通过，契约测试拦住了缺省标签路径上的非法调用，命令退出码为 `3`。`guarded-head` 在调用方先判空，构建和测试均通过，退出码为 `0`。这两条命令直接运行固定提交上的检查。

## 真实 PR 证据

| 场景 | 在哪里看 |
| --- | --- |
| PR #4 从更新事件到 CI 与评审回写 | 源提交 `66f69f8` 上的 CI 检查项 `27080641` 为 `completed/success`。评审评论 `52230169` 记录该源提交及目标提交 `479b804`。服务报告运行号为 `20261116T033518Z-2fe5fe499689`。[Gitee PR #4](https://gitee.com/FLAME-1207/langgraph-code-review/pulls/4) |
| PR #5 连续修复和推送 | 修复审计 `20261112T125731Z-d92a2fb0e4eb` 记录首次尝试未通过及之后保留的两份补丁。最终复审 `20261112T125804Z-08860c854ec7` 确认两处缺陷对应的三条候选均已解决，源分支更新至 `e4a64f4`。[Gitee PR #5](https://gitee.com/FLAME-1207/langgraph-code-review/pulls/5) |
| PR #5 门禁合并 | 合并记录 `20261114T090821Z-76da509f85bc` 的验证结果为 `matched`。实际合并提交 `479b804` 的两个父提交和文件树与预检匹配，文件树为 `72028e7`。[合并提交](https://gitee.com/FLAME-1207/langgraph-code-review/commit/479b8041f149918eb8442eaeb0886b0f86f7ad59) |

本地运行目录在 Ubuntu 的 `/home/py/langgraph-code-review/reports`。PR #4 的 Webhook 运行目录含 `contract-ci.json` 和 `review.md`。PR #5 的修复运行目录含 `pr-repair.json`，合并目录含 `merge-preflight.json` 和 `gitee-merge.json`。在 Gitee 页展示检查、评论和提交，追问版本校验细节时再打开原始报告。

## 评测结果与取舍

首轮四个受控样例分别覆盖边界缺陷、修复、纯注释改动和跨文件接口回归。同一模型使用相同的输入提交对，两种模式分别运行四次。模型的思考模式在两种配置中均关闭。最终输出按实际触发路径人工核对，重复候选只计一次检出。[评测运行说明](../README.md#阶段四第-8-步--评审对照实验)

| 模式 | 已知缺陷检出 | 误报 | 重复报告 | 总 token | 四次运行墙钟耗时之和 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 单路工具评审 | 2/2 | 0 | 0 | 13,080 | 8.170 秒 |
| 多 Agent 复核 | 2/2 | 0 | 2 | 90,108 | 25.499 秒 |

多 Agent 模式引入独立投票和可核验的复核记录，在这批样例中的检出数持平，token 约为单路的 6.9 倍。样例级结果可以解释当前流程的取舍，评估更复杂变更时还需要更大的样本。

## 简历可用表述

**基于 LangGraph 的 C++ 代码评审与修复工作流**

Python · LangGraph · DeepSeek API · Git · Gitee Webhook · SQLite

- 基于 LangGraph 编排并行缺陷发现、独立投票复核和按需仓库检索，使用 Git 固定提交与源码引文追踪评审证据。接入 Gitee Webhook，按源提交发布 CI Check Run 和评审评论。
- 实现人工确认后的连续修复与增量复审，结合构建测试、版本绑定审批和合并预检完成 Gitee 真实 PR 合并验收。测试 PR 中保留两份修复补丁，关闭两处缺陷对应的三条候选，并校验实际合入文件树。
- 构建固定提交对照评测，比较单路工具评审和多 Agent 复核的检出、重复报告、token 和耗时。首轮四个样例中两种模式均检出 2/2 个已知缺陷，并量化了独立复核的额外开销。

## 面试追问

- **为什么记录源和目标的提交哈希？** 源提交决定评审和 CI 的输入。目标提交决定合并时要验证的组合版本。审批绑定两端哈希，使提交变动后的旧审批失效。
- **目标分支改了会怎样？** PR #4 的真实更新事件携带共同祖先，Gitee API 返回的是当前目标提交。Webhook 先核对 PR 和源提交，再用 API 的当前目标提交创建或复用任务。评审报告发布前还会核对一次。
- **能保证实际合入的一定是预检版本吗？** Gitee 合并 API 无法在同一个请求里锁定源和目标哈希。程序在请求前重新读取版本，合并后读回父提交和文件树核对结果。两次操作之间存在并发窗口。
