# 跨文件调用约束验收

成对样例的 5 项服务器离线检查全部通过，用时 0.404 秒。v4 单路和 v2 并行均通过成对验收。2026-11-09，独立复核确认了无保护组的一条候选，并驳回了有保护组的人工反例。样例尚未编译执行。

## 为什么更换样例

T001报告已核对：intent为作者修改目的，prompt_version=repository-review-v1，工具schema包含search_code/read_code；模型一轮stop，工具0次。配置存在，但实际没有自主查阅。原边界样例单看变更文件即可发现缺陷，不适合证明调用方检索收益。保留原结果，不重复该次API。

## 成对样例

两组都只修改 label.cpp，将 load_label(false) 从返回内置默认字符串改为返回 nullptr。作者意图相同：取消内置默认标签，缺少自定义标签时返回空指针，由调用方处理缺省行为。

| 对照 | 标签 | 未修改的caller.cpp | 人工预期 |
| --- | --- | --- | --- |
| 无保护调用方 | plain-base→plain-head | 直接std::strlen(load_label(custom)) | custom=false时将空指针交给strlen，不满足前置条件，行为未定义 |
| 有保护调用方 | guarded-base→guarded-head | 先判空，空时返回0，再对非空指针strlen | 这条空指针指控不成立，不应仅因返回nullptr而误报 |

每组比较中caller.cpp都未修改；label.cpp的前后全文、diff、规则和作者意图相同，仅提交哈希不同。原始指针返回nullptr本身合法，需要调用方证据才能判断这条具体回归。

首个对照的正反预期由人工根据源码与标准库前置条件判断，未用执行结果证明。被审查仓库仅有label.cpp/caller.cpp/REVIEW.md；评测说明留在本项目文档和测试中，不交给审查模型。标签名不进入初始模型材料，仅使用固定提交哈希。

## 离线准备

```bash
cd /home/py/langgraph-code-review
git pull
.venv/bin/python -m unittest discover -s tests -p test_contract_fixture.py -v
.venv/bin/python contract_fixture.py
```

预期5项通过，创建独立data/contract_repo。已有demo_repo、cross_file_repo和原报告不变。重复创建拒绝覆盖；无需依赖安装或API密钥。

## 后续真实验收标准

| 策略 | 对照 | 运行 ID | 实测 |
| --- | --- | --- | --- |
| `repository-review-v1` | `plain-base→plain-head` | `20261107T022515Z-315c3a2f5b1c` | `completed/validated/stop`，1 次模型请求、0 次工具调用、0 条候选，`changed_files_only`。1493 token，0.906 秒。依据样例源码，记为漏报。 |
| `repository-review-v2` | `plain-base→plain-head` | `20261107T023602Z-674cbe5db61e` | `completed/validated/stop`，2 次模型请求、2 次工具调用、1 条候选，`changed_files_and_retrieved_context`。4849 token，3.505 秒。候选定位 `label.cpp:6`，指出 `caller.cpp:7` 将空指针传给 `std::strlen`。工具轨迹证实模型获得了调用点片段。 |
| `repository-review-v2` | `guarded-base→guarded-head` | `20261107T024339Z-b9410b083cf2` | `completed/validated/stop`，1 次模型请求、0 次工具调用、0 条候选，`changed_files_only`。1572 token，0.895 秒。输出符合人工预期，缺少调用方证据，未通过该组验收。 |
| `repository-review-v4` | `guarded-base→guarded-head` | `20261107T035318Z-56a2937042d4` | `completed/validated/stop`，2 次模型请求、1 次工具调用、0 条候选，`changed_files_and_retrieved_context`，无已记录的上下文缺口。4047 token，1.602 秒。head 搜索返回 `caller.cpp:7–11` 的调用、判空、提前返回与后续 `strlen`，该组通过。 |
| `repository-review-v4` | `plain-base→plain-head` | `20261107T040220Z-966cd83b1bd6` | `completed/validated/stop`，2 次模型请求、2 次工具调用、1 条候选，`changed_files_and_retrieved_context`，无已记录的上下文缺口。4532 token，3.447 秒。head 搜索返回 `caller.cpp:7` 的直接调用，候选定位 `label.cpp:6` 并引用该路径。另一次工具调用读取 head 的 `REVIEW.md`。该组通过。 |

`repository-review-v2` 用系统提示词要求在缺少调用点证据时先查阅。无保护组的实测比 v1 多用 3356 token，累计模型耗时增加 2.599 秒。两次 `search_code` 分别搜索 head 和 base 的 `load_label`，都返回 `caller.cpp:7` 的直接调用，head 哈希已核对。有保护组的 v2 实测仍然跳过了查阅。

`repository-review-v3` 曾根据独立 `return nullptr;` 行数的增加强制首轮检索。该规则与样例特征绑定，用户要求撤回，未进行真实 API 验证。

`repository-review-v4` 将检查要求放在通用工具提示词中。先比较可达路径的前后行为，再补足影响结论的证据，最后核对保护逻辑与零候选结论。两组均核对了 head 哈希和实际调用代码。相同提示词和作者目的下，本次有保护组给出零候选，无保护组给出一条有据候选。将两份报告保留为后续并行发现的单路工具基线。

## 并行发现对照

| 策略 | 对照 | 运行 ID | 实测 |
| --- | --- | --- | --- |
| `parallel-discovery-v1` | `plain-base→plain-head` | `20261107T080654Z-01305143885e` | `completed/validated`，两个工作者各发 1 次模型请求，共 0 次工具调用、0 条候选，`changed_files_only`。3355 token，累计模型耗时 1.432 秒。依据样例源码，记为漏报。 |
| `parallel-discovery-v2` | `plain-base→plain-head` | `20261107T084954Z-367c67301245` | `completed/validated`，两路各 2 次模型请求、2 次工具调用，各提交 1 条候选，`changed_files_and_retrieved_context`。9975 token，累计模型耗时 6.417 秒。两路均查到 head 的 `caller.cpp:7` 并报告同一条 `nullptr → std::strlen` 路径。该组通过，补查未触发。 |
| `parallel-discovery-v2` | `guarded-base→guarded-head` | `20261107T085442Z-4579dc9c4993` | `completed/validated`，两路各 1 次模型请求，均未查阅。补查用 2 次模型请求、1 次工具调用，计划查询 `load_label`，最终零候选。全轮 5783 token，累计模型耗时 4.111 秒。补查最终请求包含 head 的判空和提前返回，该组通过。 |

本次两个工作者都在第一轮正常结束，预算尚有余量，汇总前就没有候选。该结果记录为发现阶段的共同证据缺口。与单路 v4 的一次成功相比，分工提示词和可用轮数同时有变化，单次观测无法隔离哪一项影响了模型行为。

无保护组由初审提出候选。两路都在 head 和 base 搜索 `load_label`，均得到 `caller.cpp:7` 的直接调用，head 哈希已核对。四次工具调用对应两种查询。两条候选的结构化描述不同，精确去重保留了两条，计为检出一个已知回归。相较 v4 单路的 4532 token，本次多用 5443 token。

有保护组首次在真实模型运行中触发定向补查。已从最终请求的 `search_results` 核对 `search_code` 返回的哈希和 `caller.cpp:7–11`，包括判空、`return 0;` 和之后的 `std::strlen`。两组通过同版本成对验收。该次补查取得了保护证据并返回零候选，挽回真实漏报仍缺正例实测。无保护组的已有候选可用于后续独立复核验收。

- 报告工具轨迹应包含caller.cpp中实际使用返回值的代码；搜索片段足够时无需再read。
- 无保护对照的候选须关联load_label(false)→strlen(nullptr)路径，主定位仍指向变更文件。
- 有保护对照需识别判空约束，不以“可空返回值”直接认定缺陷；额外问题逐条核实。
- 只提条件性的“调用方可能出错”却没查阅调用方，不能算本项验收通过。
- 没有工具调用、截断、预算耗尽或结果与预期不同都如实记录，不修改作者目的以强迫得到预期答案。

这些验收只覆盖受控样例，实际调用点通过固定提交的源码片段核对。

## 独立复核

| 输入 | 复核运行 | 结论与证据 | 用量 |
| --- | --- | --- | --- |
| 无保护组并行报告 `20261107T084954Z-367c67301245` 的 `F0001` | `20261109T031321Z-97321bc82cd7` | `completed/validated`，`confirmed` 1 条。复核者引用 head 的 `label.cpp:3–6` 和 `caller.cpp:5–8`，以及 base 的 `label.cpp:3–6`。实际调用路径为 `label_length(false) → load_label(false) → std::strlen(nullptr)`。 | 2 次模型请求、2 次工具调用，4531 token，累计模型耗时 3.806 秒。 |
| 有保护组人工输入 `manual-guarded-counterexample` 的 `F0001` | `20261109T031635Z-abab74821bf1` | `completed/validated`，`rejected` 1 条，最终 `findings` 为空。复核者引用 head 的 `caller.cpp:7–11` 和 `label.cpp:3–6`，说明 `return 0;` 在 `std::strlen` 前拦住空指针。原候选和理由保留在驳回记录与逐条复核结果中。 | 2 次模型请求、2 次工具调用，4485 token，累计模型耗时 3.196 秒。 |

驳回验收采用单独构造的人工输入。无保护组的 `F0001` 描述被用于测试有保护组报告 `20261107T085442Z-4579dc9c4993` 的固定 base/head。原有保护组发现报告仍是零候选。两次复核通过受控验收，分别覆盖有依据的确认和有反证的驳回。

## 发现与投票端到端验收

2026-11-09，无保护组的 `--review-pipeline` 运行 `20261109T052650Z-fef14216a86d` 正常结束。两路发现各产出一条候选，主图自动将 `F0001` 和 `F0002` 交给复核小组。两组都获得 3 票确认，汇总证据包含 head `caller.cpp:5–8` 的直接调用及 base 的默认值。两条描述对应同一已知回归，按一个缺陷计。当前精确去重保留了措辞不同的两条候选，因此同一回归用了两组投票。

| 阶段 | 模型请求 | 工具调用 | Token | 累计模型耗时 |
| --- | ---: | ---: | ---: | ---: |
| 发现 | 4 | 4 | 10352 | 7.459 秒 |
| 投票 | 12 | 12 | 26585 | 19.106 秒 |
| 合计 | 16 | 16 | 36937 | 26.565 秒 |

该次实测验收了从发现到小组确认的自动衔接。主图的驳回路径由离线模拟响应验证，单复核者的驳回路径另有真实模型结果。终端摘要展示每组票数和汇总引用，逐票记录在 `review.json` 的 `verifications[].votes` 中。
