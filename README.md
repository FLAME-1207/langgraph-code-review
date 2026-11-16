# LangGraph Code Review

参考 Anthropic 公开经验，逐步构建面向 C++ 的代码评审工作流。

参考文章：[How the Claude Code team does code review](https://claude.dev/blog/solving-code-review-at-anthropic/)。本项目是独立实现，不代表 Anthropic 内部源码或技术栈。

**项目目标、阶段总览、验收清单与当前下一步：见 [项目路线图](docs/ROADMAP.md)。** 阶段进度统一维护在那里。

**主体架构与原文七层对应、已接受的检索/复核约定：见 [架构说明](docs/ARCHITECTURE.md)。**

**面试演示、真实 PR 证据和简历描述见 [演示与简历](docs/DEMO.md)。**

## Ubuntu 常用命令

在项目目录创建好 `.venv` 后，运行一次 `./reviewctl setup`。它沿用当前终端已有的凭据，并隐藏输入其余值。Gitee Webhook 密码、Gitee 私人令牌和 DeepSeek API Key 保存在本地 `.env.review.json`，在 Ubuntu 上以权限 `600` 创建，Git 会忽略该文件。

```bash
./reviewctl setup
./reviewctl webhook
```

`webhook` 在前台监听 `127.0.0.1:8765`，沿用 `reports/gitee-live-webhook` 中的任务库，并发布评审评论和 `cpp-contract`。从另一个终端运行指定 PR 的评审。

```bash
./reviewctl pr 4
./reviewctl pr 4 --json
```

`pr` 输出源和目标提交、候选数、本地门禁、构建测试、源提交在 Gitee 上的 `cpp-contract` 状态，以及报告路径。摘要最多列出前三项本地阻塞，完整证据可在对应的 `review.md` 和 `review.json` 中查看。`--json` 输出本次评审的结构化结果。Gitee CI 单独显示已发布的检查记录，本地评审退出码仍取自本地门禁。

当前默认值适用于这个项目的 C++ 契约样例。若改用其它仓库，可在 `.env.review.json` 中调整 `repo`、`reports_dir`、`webhook_reports_dir`，并将 `checks` 设为自定义构建测试 JSON 的路径或 `null`。相对路径以项目目录为准。公网入口继续使用已有的 Webhook URL 和隧道。[Webhook 配置](#验收-gitee-直接投递)

## 当前进度 · 阶段四 Gitee PR 评审

Gitee 测试 PR #2 已通过两轮真实 WebHook 验收。新建 PR 自动触发首次评审，契约测试失败并阻塞门禁；推送判空修复自动触发增量复审，两条旧候选均已解决，契约测试和门禁通过。两轮结果均已回写到同一 PR。[Webhook 验收](#阶段四第-2-步--gitee-webhook-与评论回写) · [项目路线图](docs/ROADMAP.md)

Gitee 测试 PR #4 验证了 AI 修复的自动提交与推送。模型保留缺省时返回 `nullptr` 的约定，在调用方补上判空。两条旧候选均已解决，契约测试和复审通过，Gitee 源提交 `c05a72d` 与通过门禁的提交一致。[自动推送验收](#阶段四第-3-步--自动提交并推送-ai-修复)

Gitee 测试 PR #5 验证了 `--auto-repair`。人工确认后，程序三次尝试，保留两份可累积的修复，解决两处独立缺陷对应的三条候选。最终源提交 `e4a64f4` 已在 Gitee 核对，契约测试重新运行通过。[连续修复入口](#人工确认后连续修复)

PR #5 随后通过 `--execute-merge` 合入测试目标分支 `codex/pr-webhook-base`。源提交 CI、两端版本审批、Gitee 原生准入及组合版本的构建测试全部通过。实际合并提交 `479b804` 的文件树与预检通过的文件树一致。[合并验收](#阶段四第-7-步--执行合并)

Gitee 测试 PR #4 的更新事件重投后，Webhook 自动为源提交 `66f69f8` 发布了 `cpp-contract` 检查 `27080641`，随后完成 LangGraph 评审并回写评论 `52230169`。[自动发布验收](#用-pr-4-验收自动发布)

当前已实现：本地仓库校验、固定 base/head 完整提交哈希、读取两棵提交树之间的差异、列出变更文件、生成输入 JSON。工作区与暂存区的未提交修改不参与比较。

`--intent` 始终表示作者本次修改的目的，相当于 PR 描述中的“为什么改”；它作为业务数据放入提示词，不承担“如何审查”的系统指令职责。是否查阅调用方、如何调用工具、预算与输出格式由系统提示词/工具指令控制，不要求作者每次在 intent 里手工下命令。

新增 `--with-context`：在上述输入上补充变更文件的 base/head 全文，以及 head 提交中的根目录 REVIEW.md。默认不加此参数时保持第 1 步输出。

`--graph` 只收集材料。`--review` 执行单次模型审查，`--review-tools` 执行单路查阅，`--review-parallel` 执行两路并行发现。`prepared` 和 `context_ready` 表示材料就绪，`completed` 表示所选流程正常结束。候选仍需独立复核。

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

本节前两步仍可只用标准库运行。当前全套有 87 项测试。请在安装 `requirements.txt` 的项目虚拟环境执行全套，以覆盖图和模型相关测试。实际编译用例需要 `g++` 和兼容 GNU `--wrap` 的链接器。

```bash
git clone https://gitee.com/FLAME-1207/langgraph-code-review.git
cd langgraph-code-review
python3 -m unittest discover -s tests -v
python3 demo_fixture.py
python3 -m code_review --repo data/demo_repo --base base --head buggy --intent "调整 read_value 的边界检查条件"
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
python3 -m code_review --repo data/demo_repo --base base --head buggy --intent "调整 read_value 的边界检查条件" --with-context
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
.venv/bin/python -m code_review --repo data/demo_repo --base base --head buggy --intent "调整 read_value 的边界检查条件" --graph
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
- 本节最初验证时有 17 项测试。图测试通过真实 updates 事件检查节点顺序、部分更新和跳过路径。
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

重点阅读 `code_review/findings.py`：先读 `validate_response`，再读 `candidate_errors`。所有函数末尾有中文说明。`--graph` 仍然只有两个材料收集节点，完整审查使用下面的 `--review`。

复用已有虚拟环境和样例，无需安装新依赖：

```bash
cd /home/py/langgraph-code-review
git pull
.venv/bin/python -m unittest discover -s tests -p test_findings.py -v
.venv/bin/python demo_validation.py
```

预期 9 项新测试通过，演示依次输出 `validated`、`validated`、`incomplete`、`invalid_output`。演示输入是人工响应，不是模型结果。有效候选仍带 `verification_status: unverified`。

`raw_response` 保存原文，`candidate_findings` 保存已解析的原始候选，`findings` 保存通过定位校验的子集，`validation_errors` 记录被拒原因。输出错误不能变成“无问题”，部分通过不能变成完整成功。尚未检查推理真实性。

## 第 4 步第二部分：真实单路审查

```text
START → prepare_review → collect_context → review_change → validate_findings → write_report → END
          └─ 无差异 ───────────────────────────────────────────────────────→ write_report
                                            模型请求失败 ────────────────→ write_report
```

阅读顺序：先看 `code_review/review_graph.py` 的 review/validate 和连边，再读 `prompts.py`、`model.py`、`reports.py`。模型客户端和报告目录由构图函数捕获，不进入 State；每个函数末尾保留中文说明。

先更新依赖并完成离线测试，所有测试均不会访问真实模型：

```bash
cd /home/py/langgraph-code-review
git pull
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

本节交付时有 36 项测试。单路 10 项集成测试通过 httpx.MockTransport 模拟 HTTP，覆盖正常/零候选、非法输出、截断、HTTP 500 不重试、空差异不请求、提示词预算、规则版本、报告不可覆盖及 CLI 退出码。

离线通过后，先只运行一次 `base→buggy` 的真实审查：

```bash
read -rsp "DeepSeek API Key: " DEEPSEEK_API_KEY
echo
export DEEPSEEK_API_KEY
.venv/bin/python -m code_review --repo data/demo_repo --base base --head buggy --intent "调整 read_value 的边界检查条件" --review
```

复用此前 DeepSeek 服务，默认 `deepseek-flash`，可通过 DEEPSEEK_MODEL 指定模型；关闭思考与自动重试，max_tokens=2500。--review 最多一次请求；新 --review-tools 的独立预算见后文。60 秒为每次客户端超时配置，不承诺精确的整轮截止时间。

JSON 模式及请求字段依据 [DeepSeek JSON Output](https://api-docs.deepseek.com/guides/json_mode/) 和 [Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/)。JSON 模式仍可能返回空白，需由程序判为失败；长度截断也不能算完成。源码与规则只作为输入数据，不执行仓库代码。

完整提示词（含意图、前后源码、head 行号、规则和协议）最多 48 KiB，超限在请求前失败；这是字节预算，不是精确 token 计数。返回实际 usage，缺失时为 null，不预估或捏造费用。

终端展示摘要及 `report_paths`，本地 `reports/<独立运行ID>/` 保存：

- `review.json`：固定版本证据、完整提示词、原始响应、候选、错误、用量和未运行检查等记录，不包含密钥。
- `review.md` 保存可读结果和覆盖范围。发现模式的候选为 `unverified`，独立复核模式记录具体结论。

状态：completed 为模型正常终止且程序校验通过；incomplete 为部分候选不合格；failed 为请求/输出失败；no_changes 不调用模型。退出码分别为 0（completed/no_changes）、3（failed/incomplete）、2（输入/依赖/本地读写错误）。model_attempts 记录调用尝试数，不证明远端接受或计费成功。

请求失败、截断或输出无效会保存已有证据，不自动重试。仓库/上下文读取失败发生在模型前，CLI 非零退出；此时运行目录可能为空。若写入报告失败，先检查终端打印的运行目录，勿直接重复付费调用。

三个单路样例已回传且符合预期，详见 [单路基线](docs/BASELINE.md)，不必重复付费运行。现有数据只支持这三个样例的观察，不代表通用检出率；阶段二先接仓库查阅，再实现并行发现与独立复核。

## 阶段二第 1 步：搜索与读取（离线）

阅读 `code_review/repository.py`：先看 search_code/read_code，再看 _text；所有函数末尾有中文说明。

```bash
cd /home/py/langgraph-code-review
git pull
.venv/bin/python -m unittest discover -s tests -p test_repository.py -v
```

预期8项测试通过，无需安装新依赖或提供模型密钥。测试在临时Git仓库添加 caller.cpp，再仅修改 read_value.cpp，验证工具能找到未修改调用方；不会改动现有 data/demo_repo 或原始基线。

- search_code 在固定版本做字面搜索，每条匹配附前后4行。默认5条命中、最多8条，每次最多展开6个匹配文件；截断和无法展开的文件显式记录。
- read_code 读取明确文件和行号，最多120行；结果附版本、完整提交哈希、实际行号和总行数。
- 每个工具结果最多16 KiB，超限明确报错，不用行数限制替代字节预算。
- 当前只支持C++文件及根 REVIEW.md；普通搜索命中不表示已确认语义调用关系。
- 工具现已可通过新 --review-tools 模式调用，不改变现有 --review 的单次请求行为；真实工具模型尚未验证。

## 阶段二第 2 步：工具循环（先离线验证）

对应原文 AI review 的仓库上下文能力，不是独立复核层。目前只有一个审查者，可以主动搜索/展开，再给候选：

```text
collect_context → review_change ── 工具请求 → repository_tools ─┐
                      ↑                                     │
                      └─────────────────────────────────────┘
                      └─ 最终答复 → validate_findings → write_report
```

工具协议参照 [DeepSeek Tool Calls](https://api-docs.deepseek.com/guides/tool_calls/)；应用执行工具并按 tool_call_id 回传。`model.py` 使用 bind_tools，工具名/参数经白名单分发，不执行任意shell。

阅读：`review_graph.py` 的 review 和条件边 → `tool_loop.py` 的 execute_calls/check_request_budget → `model.py` 的 complete。函数末尾有中文说明。

复用现有环境，先只进行离线验证：

```bash
cd /home/py/langgraph-code-review
git pull
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python demo_fixture.py --cross-file
```

该步最初有 54 项测试。样例仓库 `data/cross_file_repo` 包含 `context-base` 和 `context-head`。调用方 `caller.cpp` 在两个版本间不变，仅 `read_value.cpp` 发生边界变更。

新增10项测试用模拟HTTP驱动真实适配器、图与Git，覆盖搜索→读取→最终候选、工具ID配对、用量累加、无工具直接结束、模型/工具预算、错误或截断、历史预算、非法参数、空差异及CLI入口。这不证明真实模型会自主选择正确工具。

以下为T001历史命令（已运行且工具0次，不要重复；当前下一步见本节末尾的新对照链接）：

```bash
.venv/bin/python -m code_review --repo data/cross_file_repo --base context-base --head context-head --intent "调整 read_value 的边界检查条件" --review-tools
```

- 需要终端中已有的 DEEPSEEK_API_KEY；不要把此命令当成离线演示。最多4次模型调用、6次工具尝试，无自动重试。
- 每次模型请求前把历史和工具schema一起检查，最多48 KiB；模型预算耗尽停止，不强迫生成零问题。工具批次超过剩余预算则整批不执行。
- `usage` 汇总每轮标准token字段，任一轮缺失或请求失败时为null，逐轮原始统计在 model_history。耗时汇总只包含成功返回的模型调用；请求失败后汇总耗时为null。
- `tool_trace` 保存每次工具名、参数和原始结果，conversation 保存原ID配对的历史，model_history 保留各轮正文/调用/用量，tool_schemas 保留实际工具定义。模型客户端和密钥不进State。
- coverage=changed_files_and_retrieved_context 表示使用过查阅工具，不等于完整调用图或查遍全仓库；未使用工具则保持 changed_files_only。
- 本版保守处理：任一工具失败或搜索截断都记录 context_gaps，最终JSON合格也标 incomplete；暂不自动把后续查阅认定为缺口已消除。仍可保留有效候选供人工查看。
- 最终候选主位置仍须是变更文件，额外调用方证据保存在工具轨迹及候选说明中；尚无单独辅助证据字段或独立语义复核。
- 当前跨文件样例用于协议和查询验证，边界缺陷单看变更文件也能发现，不能用它证明跨文件检出率提升；更强依赖调用方的回归与约束反例后续增补。

本次重点核对 model_attempts/tool_attempts/coverage/context_gaps，以及报告中 tool_trace 是否出现未修改 caller.cpp 的搜索片段或读取内容；模型可仅搜索便获得足够代码，不必强制调用两个工具。若计数为零，即便正确报告边界缺陷也尚未验证真实查阅能力；若失败或不完整，保留结果先分析，不重复请求。

T001 的工具调用为 0 次。后续 v4 已在新的成对样例上验证实际查阅。两次结果见 [单路基线](docs/BASELINE.md) 和 [跨文件调用约束验收](docs/CROSS_FILE_EVAL.md)。

## 阶段二第 3 步 · 并行发现

在已有项目虚拟环境中执行定向离线测试，测试会创建临时样例仓库。

```bash
.venv/bin/python -m unittest discover -s tests -p test_parallel_review.py -v
```

已有 `data/contract_repo` 时，可用同一作者目的运行真实模型对照。

```bash
.venv/bin/python -m code_review \
  --repo data/contract_repo \
  --base plain-base \
  --head plain-head \
  --intent "取消内置默认标签，缺少自定义标签时返回空指针，由调用方处理缺省行为" \
  --review-parallel
```

两路各最多 2 次模型请求、3 次工具调用。终端 `workers` 展示两路状态和计数，`review.json` 的 `workers` 保留原始响应和工具轨迹。汇总候选的 `sources` 指向原分支及候选 ID。某一路失败时，另一条的有效候选仍会保留，运行状态为 `incomplete`。

两路都正常结束、返回零候选且未调用工具时，`evidence_check` 会使用剩余预算。模型先给出至多 3 个互异的字面查询及理由，程序搜索固定 head，最后将片段交给模型输出候选。查询优先使用函数名，也接受命名空间及函数签名片段，与 `search_code` 共用单行字符串校验。空计划保留理由和原覆盖范围，计划无效或查阅失败会留下错误记录。总上限为 4 次模型请求、6 次工具调用。`model_elapsed_seconds` 是所有模型请求的累计耗时，墙钟耗时可由报告起止时间计算。

## 阶段二第 4 步 · 独立复核

先在已有虚拟环境运行 8 项离线测试，测试使用人工候选、人工模型响应和真实 Git 源码。

```bash
.venv/bin/python -m unittest discover -s tests -p test_verification.py -v
```

复核入口从已有发现报告读取冻结的提交和修改目的，重新从 Git 收集材料，并为每条候选建立独立会话。下面选择已保存的无保护组 `F0001`，最多请求模型 3 次。

```bash
.venv/bin/python -m code_review \
  --verify-report reports/20261107T084954Z-367c67301245/review.json \
  --finding-id F0001
```

`--finding-id` 可重复指定，省略时按原报告顺序复核全部候选。仓库迁移后可用 `--repo` 指定位置。每条候选最多 3 次模型请求、4 次工具调用，整轮最多 8 次请求、12 次工具调用。用完预算的候选保留为 `uncertain`，附具体原因。

复核输出包含 `confirmed`、`rejected`、`uncertain` 及理由和原文引用。每条引用附 base/head、路径、行号和程序补入的提交哈希，引用范围必须在本轮实际提供的源码中。源码存在、引文匹配和模型的语义判断分别记录。工具失败或截断会保留上下文缺口。

结果保存在新的报告目录。`findings` 汇总已确认候选，`rejected_findings` 和 `uncertain_findings` 保留其余候选，`verifications` 保存每条的请求、工具轨迹、结论与错误。`source_report_sha256` 记录来源内容哈希。`completed` 表示复核流程结束，具体结果看 `verification_summary`。首版每候选运行一个复核者。

## 阶段二第 5 步 · 主图与小组投票

先运行 6 项离线测试。测试使用真实 Git 代码和人工模型响应。

```bash
.venv/bin/python -m unittest discover -s tests -p test_review_pipeline.py -v
```

服务器的离线测试通过后，用已有无保护组验证真实模型端到端运行。

```bash
.venv/bin/python -m code_review \
  --repo data/contract_repo \
  --base plain-base \
  --head plain-head \
  --intent "取消内置默认标签，缺少自定义标签时返回空指针，由调用方处理缺省行为" \
  --review-pipeline
```

主图把汇总候选直接传给复核子图。3 名投票者使用相同标准，分别核对同一条候选的触发条件、执行路径和影响。确认需要支持证据，驳回需要能推翻候选的源码反证。证据不足时投 `uncertain`。至少 2 张有效同向票才确认或驳回，未达阈值的候选留作未决。首版按严重性优先选 2 条候选，同级沿用发现顺序。未安排投票的候选留作未决，零候选直接出报告。

报告的 `candidates` 保留原候选，`findings` 收录确认结果，`rejected_findings` 与 `uncertain_findings` 保留其他候选。`verifications[].votes` 保存每张票、源码引用和工具轨迹。`discovery` 与 `voting` 分别记录两阶段开销。发现阶段最多 4 次模型请求、6 次工具调用，投票阶段最多 18 次请求、24 次工具调用，整轮上限为 22 次和 30 次。可用 `--verify-report` 从该报告单独重跑任一原候选。

## 阶段三第 1 步 · 固定提交自动检查

`contract` 是给受信任 C++ 样例预设的检查配置。程序从固定 head 读取 `label.cpp`、`caller.cpp`，在临时目录用 `g++` 构建项目提供的测试入口，再运行测试。测试要求 `load_label(false)` 返回 `nullptr`，调用方安全处理缺省值并返回长度 `0`。GNU 链接器的 `--wrap` 会在调用 `strlen` 前捕获空指针并返回失败。

使用已有的 `data/contract_repo` 对照两个提交。独立检查只需 Git、Python 和编译器。

```bash
.venv/bin/python -m code_review --repo data/contract_repo --head guarded-head --run-checks contract
.venv/bin/python -m code_review --repo data/contract_repo --head plain-head --run-checks contract
```

有保护组预期构建和测试均通过，退出码为 0。无保护组预期构建通过、测试失败，CLI 退出码为 3，日志包含 `passed nullptr to strlen`。每次运行生成 `checks.json`，保存提交哈希、命令、退出码、耗时和日志。

给已有的 `--review-pipeline` 命令追加 `--checks-profile contract`，检查节点在投票后执行，证据随 `review.json` 保存。`check_gate` 单独记录构建与测试是否通过。必需检查缺失、未执行、失败、超时或提交哈希不一致都会阻塞。启用检查后，即使评审状态为 `completed`，检查门禁阻塞时 CLI 也返回 3。

### 检查其他仓库

把项目已有的构建、测试命令写入调用者维护的 JSON 文件。每条命令用参数数组表示，各步骤在同一个固定 head 快照目录中按顺序执行。下面适用于已经配置 CMake 和 CTest 的项目。

```json
{
  "build": [
    ["cmake", "-S", ".", "-B", "build", "-DCMAKE_BUILD_TYPE=Release"],
    ["cmake", "--build", "build", "--config", "Release"]
  ],
  "tests": [
    ["ctest", "--test-dir", "build", "-C", "Release", "--output-on-failure", "--no-tests=error"]
  ]
}
```

```bash
.venv/bin/python -m code_review \
  --repo /path/to/local-project --head HEAD \
  --run-checks --checks-config /path/to/project-checks.json
```

需要主图一起执行时，在 `--review-pipeline` 命令里追加 `--checks-config /path/to/project-checks.json`。多步检查的报告会记录各执行步骤。构建失败时跳过测试。报告保存配置路径和 SHA-256 指纹。

检查环境需要已有的工具链和依赖。只在受信任的仓库和配置上运行，临时目录提供干净的源码快照。当前支持最多 512 个普通文件，单文件最多 2 MiB，快照共 64 MiB。配置中每阶段最多 8 条命令，单条构建和测试命令的超时分别为 120 秒和 60 秒。

在服务器运行以下定向测试，可以验收成对样例、独立 C++ 仓库、退出码和主图接线。

```bash
.venv/bin/python -m unittest discover -s tests -p test_automated_checks.py -v
```

## 阶段三第 2 步 · 独立安全评审

给 `--review-pipeline` 追加 `--security-review`，安全分支与普通候选发现同时启动。两者共用固定提交材料，各自维护会话、查阅记录和结果。安全发现最多 3 次模型请求和 4 次只读工具调用。安全复核另有 18 次模型请求和 24 次工具调用上限，主图合计最多 43 次模型请求和 58 次工具调用。顶层用量统计普通发现与投票，安全发现用量见 `security_review`，安全复核用量见 `security_review.voting`。

安全候选用 `S` 前缀的编号单独保存。安全复核独立选严重性最高的 2 条候选，每条由 3 位复核者分别查证同一条安全路径，至少 2 张有效同向票才确认或驳回。确认的问题继续阻塞。驳回保留反证并解除该候选的阻塞。未达阈值或超出额度的候选留作未决，继续阻塞。安全发现失败或未完成也会阻塞。阻塞时 `security_gate` 为 `blocked`，CLI 返回 3。空差异的门禁记为 `not_applicable`。

`security_review` 中的 `candidates` 保留原候选，`findings`、`rejected_findings` 和 `uncertain_findings` 分别记录三类结果。`verifications` 保存逐票理由、原文引用和工具轨迹。

```bash
.venv/bin/python -m unittest discover -s tests -p test_security_review.py -v
.venv/bin/python security_fixture.py

.venv/bin/python -m code_review --repo data/security_repo \
  --base security-base --head security-unsafe \
  --intent "调整命令行标签的输出方式" --review-pipeline --security-review

.venv/bin/python -m code_review --repo data/security_repo \
  --base security-unsafe --head security-fixed \
  --intent "调整命令行标签的输出方式" --review-pipeline --security-review
```

离线测试用人工模型响应验证分支并发、固定 head 查阅、投票和阻塞路径。真实模型的漏洞组预期至少两票确认，门禁为 `blocked`。核对复核者是否引用未修改的 `main.cpp` 中传入的命令行参数。修复组预期无开放或未决候选，门禁为 `passed`。

## 阶段三第 3 步 · 统一门禁

`--review-pipeline` 会在相关分支完成后生成 `review_gate`。它记录固定 `head_sha`、各分支的状态和所有阻塞原因。普通复核始终参与判断，`--security-review` 启用安全复核，`--checks-profile` 或 `--checks-config` 启用构建和测试。未启用的可选分支记为 `not_required`。

- 普通复核或安全复核有确认开放、未决的候选时阻塞，记录候选编号。驳回候选留在各自报告。
- 已启用的阶段若缺失结果、版本不一致或未达到通过条件，也会阻塞。构建、测试等具体原因仍来自 `check_gate`。
- 空差异跳过模型评审，普通和已启用的安全复核记为 `not_applicable`。显式配置的构建和测试照常执行。

统一门禁控制主图的 CLI 退出码，`blocked` 返回 3，`passed` 或 `not_applicable` 返回 0。普通评审 `status` 仍表示流程执行状态，因此即使它是 `completed`，有开放候选时仍会阻塞。Gitee 合并保护属于后续工作。

```bash
for suite in test_review_pipeline.py test_security_review.py test_automated_checks.py; do
  .venv/bin/python -m unittest discover -s tests -p "$suite" -v || break
done
```

## 阶段三第 4 步 · 持久化人工处理

安装更新后的依赖，并运行离线测试。

```bash
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -p test_human_review.py -v
```

在已有的 `--review-pipeline` 命令追加 `--human-review`。机器流程写完 `review.json` 后，有开放或未决候选才启动人工子流程。人工流程把固定 head、候选和原始门禁写入本轮目录中的 `human-review.sqlite3`，在 `interrupt()` 暂停。交互终端会逐条显示候选和证据，直接询问是否尝试 AI 修复。选择 `y` 授权尝试修复，`c` 确认问题，`r` 驳回并填写理由。安全候选可确认或驳回。回车保留暂停，尚未提交的选择丢弃。

非交互输入或显式设置 `--non-interactive` 时，程序保存检查点后退出。暂停时 `human_review.status` 为 `awaiting_human`，门禁仍为 `blocked`，退出码为 3。

另一个进程可用下面的命令查看状态。将 `RUN_DIR` 设为机器运行输出的报告目录。

```bash
.venv/bin/python -m code_review --resume-human-review "$RUN_DIR"
```

要在新终端继续回答，在查询命令后追加 `--interactive`。如果选择 AI 修复，程序保存人工决定后调用模型一次，由模型根据改动意图和复核证据选择文件。选中多条待修候选时，先输入要修复的已有候选编号。本轮只生成一份补丁。

将查看结果里的 `review_id`、完整 `head_sha` 和候选编号填入 UTF-8 决定文件。每条待处理候选填写一条决定。下面以单条候选为例。

```json
{
  "review_id": "填写原评审编号",
  "head_sha": "填写原评审的完整 head_sha",
  "reviewer": "填写本地评审人标识",
  "decisions": [
    {"finding_id": "F0001", "action": "request_fix", "reason": "请修复边界判断并补等于上界的测试"}
  ]
}
```

```bash
.venv/bin/python -m code_review --resume-human-review "$RUN_DIR" --decisions decisions.json
```

`reject` 解除该候选的阻塞，`confirm` 和 `request_fix` 都保留开放阻塞。构建失败、评审阶段不完整等独立阻塞仍保留。恢复只读取检查点，跳过模型和构建，原机器报告保留。人工决定、理由、UTC 时间和更新后的门禁可用同一查看命令读取。重复提交相同决定返回已保存结果。评审人标识由本地操作者填写，平台身份验证与跨提交复审属于后续工作。

## 阶段三第 5 步 · 风险分级与人工审批

调用者提供仓库维护者管理的策略文件，在 `--review-pipeline` 命令中追加 `--risk-policy risk-policy.json --author maintainer`。以下策略是示例，按目标仓库的目录和人员调整。

```json
{
  "low_risk_paths": ["examples/*"],
  "sensitive_paths": ["src/io/*", "REVIEW.md"],
  "high_risk_paths": ["src/auth/*"],
  "trusted_authors": ["maintainer"],
  "reviewers": ["alice", "bob"]
}
```

风险根据固定提交差异中的路径确定。任一高风险路径使变更为高风险。任一敏感路径或未列为低风险的路径使变更至少为中风险。所有路径均为低风险时才归为低风险。模式区分大小写，`*` 可匹配子目录中的路径。可信作者的低、中、高风险变更分别需要 0、1、2 人。其他作者的非空变更需要 2 人。空差异无需审批。当前评审主图的变更文件范围为 C++ 文件和根目录 `REVIEW.md`。

原机器报告仍保留机器门禁。启用风险审批后，CLI 的 `review_gate` 还会显示 `human_approval` 和剩余审批人数。风险分级、原策略和审批保存在本轮目录的 `approvals.sqlite3`。用以下命令查询当前门禁，其中 `RUN_DIR` 为本轮报告目录。

```bash
.venv/bin/python -m code_review --review-approval "$RUN_DIR"
```

处理完开放候选和其他机器阻塞后，名单中的每位审批人单独提交一次。下面是审批文件示例，从查询结果复制原评审编号和完整提交哈希。

```json
{
  "review_id": "填写原评审编号",
  "head_sha": "填写完整 head_sha",
  "reviewer": "alice",
  "reason": "已核对改动和验证结果"
}
```

```bash
.venv/bin/python -m code_review --review-approval "$RUN_DIR" --approval-file approval.json
.venv/bin/python -m unittest discover -s tests -p test_approval.py -v
```

审批人标识按小写比较，同一人最多计一次。处理候选和批准整个提交是两个独立操作。审批与本轮评审及固定 head 绑定，新运行重新收集审批。作者与审批人身份由本地操作者填写，平台身份验证留到 PR 集成。

## 阶段三第 6 步 · 增量复审

以旧主图的 `review.json` 和修复后的后继提交发起复审。下面以成对样例为例。先对 `plain-base → plain-head` 运行普通主图，将该报告路径填入 `SOURCE_REPORT`。再用 `guarded-head` 复审调用方的人工修复。

```bash
.venv/bin/python -m code_review --review-pipeline \
  --re-review "$SOURCE_REPORT" --head guarded-head \
  --intent "调用方在计算长度前先判空"
```

本轮 `base` 自动取旧报告的固定 head，`--repo` 可覆盖仓库位置。新的发现分支评审两次提交之间的差异。旧问题分支另行复查开放和未决的候选，并保留原问题编号。原运行目录中的人工驳回记录会排除对应候选。

- `resolved` 表示复核者用新 head 中的源码反证排除了旧问题。
- `still_present` 或 `unresolved` 继续阻塞。模型失败、预算不足、空差异或缺少新 head 引文也会保留旧问题。
- 每轮旧问题复查最多 8 次模型请求和 12 次只读查阅，最多连续 3 轮。逐条结论和证据保存在 `incremental_review` 中。

保留旧运行目录，复审时重新提供旧运行使用的安全评审、自动检查和审批选项。启用审批时，从最初 base 到最新 head 的完整差异决定风险，新的提交重新收集审批。

```bash
.venv/bin/python -m unittest discover -s tests -p test_incremental.py -v
```

## 阶段三第 7 步 · 受控 AI 修复

在人工处理的终端提示中选 `y`，即可尝试生成补丁。已有 `confirm` 或 `request_fix` 决定时，也可使用下面的独立入口。

```bash
.venv/bin/python -m code_review --repair-report "$SOURCE_REPORT" \
  --finding-id F0001
```

模型从候选位置和复核所引用的 head 源码中选择修复所需的已有 C++ 文件。接口和调用方需要一起调整时，可以在同一份补丁中修改多个文件，每个文件提交一处连续原文替换。以空标签样例为例，候选位置是 `label.cpp`，复核还引用了调用方 `caller.cpp`，模型可以只选调用方做判空。需要手动限定到一个文件时，可追加 `--repair-file caller.cpp`。

程序校验所有目标和原文在固定源码中的唯一匹配，再在临时目录生成并试应用整份补丁。成功时返回 `patch_ready`，`targets` 列出本轮修改的文件。单文件修复也会在 `target` 中保存原有的文件名字段。新目录保存 `repair.patch` 和 `repair.json`。任一项无效或整份补丁无法重放时保存失败记录，CLI 返回 3。

将 `PATCH` 和 `ORIGINAL_HEAD` 分别设为修复摘要中的补丁绝对路径和 `head_sha`。在独立工作区应用补丁并审阅差异。

```bash
FIX_TREE="$PWD/data/label-repair-worktree"
git -C data/contract_repo worktree add -b repair/label-null "$FIX_TREE" "$ORIGINAL_HEAD"
git -C "$FIX_TREE" apply --check "$PATCH"
git -C "$FIX_TREE" apply "$PATCH"
git -C "$FIX_TREE" diff
```

审阅后提交改动，取得新提交的完整哈希，再运行构建、测试和增量复审。以下以已有 `contract` 检查预设为例。

```bash
git -C "$FIX_TREE" add -- caller.cpp
git -C "$FIX_TREE" commit -m "Check the label before taking its length"
REPAIRED_HEAD=$(git -C "$FIX_TREE" rev-parse HEAD)
.venv/bin/python -m code_review --review-pipeline --re-review "$SOURCE_REPORT" \
  --head "$REPAIRED_HEAD" --intent "在读取标签长度前检查空值" --checks-profile contract
```

`patch_ready` 只表示补丁可重放。关闭旧问题仍以新提交的复审证据为准。原运行启用的安全评审、检查或风险审批选项须继续提供。

```bash
.venv/bin/python -m unittest discover -s tests -p test_repair.py -v
```

## 阶段四第 1 步 · Gitee PR 评审与复审

`--gitee-pr` 从 `--repo` 的 Gitee `origin` 确定仓库，读取指定 PR 的目标提交、源提交和描述。程序按需获取本地缺少的 Git 对象，从两个提交的共同祖先到 PR 源提交生成首次评审差异。报告保存 PR 编号、目标提交、共同祖先和评审 head。PR 描述为空时使用标题，也可以用 `--intent` 指定修改目的。公开 PR 可直接读取。私有 PR 的 API 凭据使用 `GITEE_TOKEN`，Git 获取对象沿用 `origin` 的凭据配置。

用已有 `data/contract_repo` 创建一个测试 PR。若尚无样例，先运行 `.venv/bin/python contract_fixture.py`。在项目仓库的终端运行以下命令，将样例提交推到两个测试分支。

```bash
GITEE_REPO=https://gitee.com/FLAME-1207/langgraph-code-review.git
git -C data/contract_repo push "$GITEE_REPO" \
  plain-base:refs/heads/codex/pr-contract-base \
  plain-head:refs/heads/codex/pr-contract-fix
```

推送后，在 Gitee 仓库的 Pull Requests 页面点击新建。源分支选 `codex/pr-contract-fix`，目标分支选 `codex/pr-contract-base`，描述可填「取消内置默认标签，缺少自定义标签时返回空指针，由调用方处理缺省行为」。点击创建后，从 PR 详情页的 `/pulls/编号` 取得实际编号，并保持 PR 打开以便第二轮复审。若 API 返回 `Pull Request not found`，先在该仓库的 PR 列表确认已经创建。把 `PR_NUMBER` 设为实际编号，在已设置 `DEEPSEEK_API_KEY` 的终端运行。

```bash
.venv/bin/python -m unittest discover -s tests -p test_gitee_pr.py -v
.venv/bin/python -m code_review --repo . --review-pipeline \
  --gitee-pr "$PR_NUMBER" --checks-profile contract
```

首次报告中核对 `gitee_pr.head_sha`、契约测试失败和开放候选。门禁阻塞时 CLI 返回 `3`，报告仍可用于复审。保存本轮 `review.json` 路径为 `SOURCE_REPORT`，然后推送样例的判空修复并用同一个 PR 编号复审。

```bash
git -C data/contract_repo push "$GITEE_REPO" guarded-head:refs/heads/codex/pr-contract-fix
.venv/bin/python -m code_review --repo . --review-pipeline \
  --gitee-pr "$PR_NUMBER" --re-review "$SOURCE_REPORT" \
  --intent "调用方判空后再计算标签长度，缺少标签时返回 0" --checks-profile contract
```

复审要求旧报告来自同一个 PR，目标分支和共同祖先一致，且当前 head 是旧 head 的后继提交。核对旧候选的 `resolved` 和新 head 引文，以及同一提交的构建、测试和统一门禁。当前入口由终端触发，报告保存到本地。

## 阶段四第 2 步 · Gitee Webhook 与评论回写

在 Ubuntu 终端运行定向测试，然后启动服务。启动前沿用已设置的 `DEEPSEEK_API_KEY`，输入一个用于此 WebHook 的密码。这里的 `contract` 用于受信任的同仓库 C++ 样例。

```bash
cd /home/py/langgraph-code-review
.venv/bin/python -m unittest discover -s tests -p test_gitee_webhook.py -v

read -rsp 'Gitee WebHook 密码: ' GITEE_WEBHOOK_PASSWORD
echo
export GITEE_WEBHOOK_PASSWORD
.venv/bin/python -m code_review.gitee_webhook --repo . --checks-profile contract
```

保留服务终端。在第二个 Ubuntu 终端，可读取仍处于打开状态的 PR #1 并在本机重放一次更新事件。输入同一个 WebHook 密码。下面的两次投递应返回相同的 `job_id`，服务终端只生成一份报告。

```bash
cd /home/py/langgraph-code-review
.venv/bin/python - <<'PY'
from getpass import getpass
import json
from urllib.request import Request, urlopen

api = "https://gitee.com/api/v5/repos/FLAME-1207/langgraph-code-review/pulls/1"
with urlopen(Request(api, headers={"Accept": "application/json"}), timeout=15) as response:
    pr = json.load(response)
event = {"hook_name": "pull_request", "action": "update", "pull_request": pr,
         "password": getpass("Gitee WebHook 密码: ")}
data = json.dumps(event).encode("utf-8")
for _ in range(2):
    request = Request("http://127.0.0.1:8765/webhooks/gitee", data=data,
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=10) as response:
        print(response.status, response.read().decode("utf-8"))
PY
```

任务保存在 `reports/gitee-webhook/jobs.sqlite3`。评审完成时服务终端显示 `reviewed` 和 `review.json` 路径，同目录的 `pr-comment.md` 是评论预览。新提交若承接同一 PR 的兼容报告，后台会自动采用增量复审。过期或已关闭的 PR 记录为 `superseded`。运行中断时保留任务状态和已有文件，核对已有报告后再处理。发布请求失败记录为 `publish_failed`，原事件重发仍返回原任务，可在 PR 页面核对实际发布情况。

接收真实 Gitee 请求时，让已有 HTTPS 入口将 `/webhooks/gitee` 转发至本机 `127.0.0.1:8765`。在仓库 **管理 → WebHooks** 添加该 HTTPS URL，设置同一个密码并选择 **Pull Request**。在受信任的测试分支新建 PR、再推送修复，观察任务分别生成首次评审和增量复审。对带本机构建配置的服务，自动检查只执行同仓库提交。跨 Fork 的自动构建交给隔离 CI。[Gitee WebHook 文档](https://help.gitee.com/webhook/how-to-add-webhook/)

要发布真实评论，在启动终端设置有 PR 评论权限的 `GITEE_TOKEN`，并追加 `--publish-comments`。可先用 `--reports-dir reports/gitee-comment-check` 单独验收，将尚未发布评论的 PR #1 版本再投递两次。服务复核当前 PR 版本后发布一条绑定提交的本地门禁摘要，任务状态为 `published` 时会记录评论编号。[Gitee API](https://gitee.com/api/v5/swagger)

### 验收 Gitee 直接投递

在原服务终端停止上一轮监听，保留 `GITEE_WEBHOOK_PASSWORD`、`GITEE_TOKEN` 和 `DEEPSEEK_API_KEY`，拉取更新后启动独立验收任务库。

```bash
cd /home/py/langgraph-code-review
git pull --ff-only
.venv/bin/python -m code_review.gitee_webhook --repo . \
  --checks-profile contract --publish-comments \
  --reports-dir reports/gitee-live-webhook
```

已有公网 HTTPS 入口时，转发 `/webhooks/gitee` 到 `127.0.0.1:8765`。也可在 Ubuntu 的另一个终端运行 Cloudflare Quick Tunnel。该地址随隧道进程启动，适用于临时测试。以下命令从 Cloudflare 软件源下载 Ubuntu `amd64` 或 `arm64` 的压缩包，解包到样例目录后直接运行。[Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) · [Cloudflare 软件源](https://pkg.cloudflare.com/)

```bash
cd /home/py/langgraph-code-review
curl -fL -o data/cloudflared.deb \
  "https://pkg.cloudflare.com/cloudflared/pool/main/c/cloudflared/cloudflared_2026.10.7_$(dpkg --print-architecture).deb" \
  && dpkg-deb -x data/cloudflared.deb data/cloudflared-pkg \
  && ./data/cloudflared-pkg/usr/bin/cloudflared tunnel --url http://127.0.0.1:8765
```

将生成的 `https://…trycloudflare.com` 加上 `/webhooks/gitee`，填到 Gitee 仓库 **管理 → WebHooks**。选择 **Pull Request**，密码填写 `GITEE_WEBHOOK_PASSWORD` 对应的值。保持服务和隧道终端运行。点击 Gitee 的 **测试** 后，密码正确的测试投递返回 `200` 和 `{"status":"ping"}`，真实评审由接下来的 PR 操作触发。[Gitee WebHook 文档](https://help.gitee.com/webhook/how-to-add-webhook/)

日志出现 `Registered tunnel connection` 表示 `cloudflared` 已连接 Cloudflare。SSH 断开后，用 `pgrep -af '[c]loudflared tunnel'` 检查进程，再用 `curl -i --max-time 5 http://127.0.0.1:8765/webhooks/gitee` 检查本机接收端。当前处理器收到 GET 时返回 `501`，可用来确认它仍在监听。重启临时隧道后使用新打印的 HTTPS 地址。[Cloudflare 排查说明](https://developers.cloudflare.com/tunnel/troubleshooting/)

推送两条独立测试分支，再从 `codex/pr-webhook-fix` 向 `codex/pr-webhook-base` 创建新 PR。描述可沿用「取消内置默认标签，缺少自定义标签时返回空指针，由调用方处理缺省行为」。等待服务终端出现 `published`，核对 PR 首条摘要显示缺陷版本的测试和门禁阻塞。

```bash
cd /home/py/langgraph-code-review
git -C data/contract_repo push https://gitee.com/FLAME-1207/langgraph-code-review.git \
  plain-base:refs/heads/codex/pr-webhook-base \
  plain-head:refs/heads/codex/pr-webhook-fix
```

往同一个 PR 的源分支推送判空修复。核对服务自动生成新报告，旧候选关闭，评论记录新提交及通过的门禁。

```bash
git -C data/contract_repo push https://gitee.com/FLAME-1207/langgraph-code-review.git \
  guarded-head:refs/heads/codex/pr-webhook-fix
```

验收结束后可停掉临时隧道，并在 Gitee 移除该临时 WebHook。

## 阶段四第 3 步 · 自动提交并推送 AI 修复

### 人工确认后连续修复

在 Ubuntu 交互终端预先配置 `DEEPSEEK_API_KEY` 和能推送源分支的 Git 凭据。使用 HTTPS 且终端未缓存凭据时，可在启动前配置 `GIT_ASKPASS`。同仓库 Gitee PR 可用一个命令跑首次评审、人工确认和后续修复。

```bash
cd /home/py/langgraph-code-review
read -rp '输入 Gitee 测试 PR 编号: ' PR_NUMBER
.venv/bin/python -m code_review --repo . --gitee-pr "$PR_NUMBER" \
  --review-pipeline --auto-repair --checks-profile contract
```

对候选选 `c` 确认或 `r` 驳回。全部决定保存后，程序按剩余候选自动尝试修复。每次复审都回查全部原问题，同一补丁关闭的重复候选会直接跳过。程序可以在本地累积通过复核的部分修复，每条普通候选最多尝试两次，重试时带上上一轮失败原因。最后一次构建、测试、复审均通过才会推送。如果剩余问题超出支持范围或尝试用完，结果为 `unresolved`，`pr-repair.json` 保存失败原因和本地版本。

终端主报告仍记录首次评审，`repair.review` 记录最终修复提交的门禁。此入口自动尝试人工确认的普通 C++ 候选，确认的安全候选或其他剩余阻塞也会出现在最终状态中。

### 手动选择一条候选修复

`--repair-report` 配合 `--push-repair` 使用已有 Gitee PR 报告和人工决定。AI 生成 `repair.patch` 后，程序在隔离 Git 暂存区应用该补丁并创建本地提交。构建、测试和增量复审均以这个提交为 head。旧问题全部解决且机器门禁通过后，程序再次读取 PR 状态，确认远端源分支仍指向原提交，再推送同一个修复提交。目标分支的合并由平台审批和合并流程处理。

用一个新的同仓库测试 PR 验收。将样例的 `plain-head` 推到新源分支 `codex/pr-ai-repair`，在 Gitee 从该分支向已有的 `codex/pr-webhook-base` 创建 PR。

```bash
cd /home/py/langgraph-code-review
git -C /home/py/langgraph-code-review/data/contract_repo push \
  https://gitee.com/FLAME-1207/langgraph-code-review.git \
  plain-head:refs/heads/codex/pr-ai-repair
```

在有 `DEEPSEEK_API_KEY` 的交互终端启动评审，沿用 Gitee PR 的描述。对要保留的问题选 `c` 确认，记下候选 ID 和原始 `review.json` 的路径。Git 推送使用 `origin` 的 Git 凭据配置，私有 PR 的详情读取使用 `GITEE_TOKEN`。

```bash
read -rp '输入 Gitee 测试 PR 编号: ' PR_NUMBER
.venv/bin/python -m code_review --repo . --gitee-pr "$PR_NUMBER" \
  --review-pipeline --human-review --checks-profile contract

read -rp '输入原始 review.json 路径: ' SOURCE_REPORT
read -rp '输入要修复的候选 ID: ' FINDING_ID
.venv/bin/python -m code_review --repair-report "$SOURCE_REPORT" \
  --finding-id "$FINDING_ID" --checks-profile contract --push-repair
```

运行摘要 `status: pushed` 表示已更新 PR 源分支。核对 Gitee 的新源提交、`repair_head_sha` 和复审的 `review_gate.head_sha` 是否相同。`pr-repair.json` 记录补丁、复审结果和本地提交引用。若门禁阻塞，结果为 `blocked`，可在对应 `review.json` 查看原因。若为 `push_unconfirmed`，先用 Gitee 当前源提交核对推送结果。

使用自定义检查时传入原来的 `--checks-config`。原报告启用的独立安全评审会在修复提交上重跑。原报告启用了风险审批时，提供本轮 `--risk-policy` 和 `--author`，程序为新版本生成单独的审批记录。WebHook 服务运行期间，推送事件仍会触发服务端复审与评论回写。

## 阶段四第 4 步 · 合并预检

使用 `--merge-preflight` 读取 Gitee PR 当前的源提交和目标提交，在隔离 Git 工作区试合并。干净合并会生成本地组合提交，构建和测试都绑定其哈希。冲突时记录文件路径，跳过构建和测试。目标提交已经包含源提交时直接检查目标树。

```bash
cd /home/py/langgraph-code-review
.venv/bin/python -m code_review --repo . --gitee-pr 5 \
  --merge-preflight --checks-profile contract
```

其它仓库使用各自的 `--checks-config`。检查结束后程序重新读取 PR，期间源提交或目标提交发生变化会阻塞本次门禁。报告 `merge-preflight.json` 保留源和目标哈希、组合提交、构建测试和阻塞原因。退出码 `0` 表示预检通过，`3` 表示阻塞。命令无需模型密钥，组合提交保留在本地的 `refs/code-review/merge-preflight/`。

## 阶段四第 5 步 · Gitee 检查与风险审批

在合并预检命令中追加 `--require-ci CHECK` 可以要求一项 Gitee Check Run。参数可重复。每项检查按固定源提交查询，只采用同名的最新运行，其提交哈希必须一致，状态和结论必须分别为 `completed` 和 `success`。检查由 CI 在 Gitee 上发布，预检读取已发布的结果。[Gitee Checks API](https://gitee.com/api/v5/swagger#/Checks/getV5ReposOwnerRepoCommitsRefCheckRuns)

追加 `--risk-policy FILE` 可复用阶段三的风险策略格式。合并预检根据目标提交到组合提交的变更路径分级，并从 Gitee PR 读取作者账号。需要审批时，报告的 `risk_approval.approval_command` 会输出一条可复制的命令。名单中的审批人使用自己的 Gitee 账号，把整条命令单独发在该 PR 的评论区。

```text
/approve-merge <完整源提交哈希> <完整目标提交哈希>
/revoke-merge <完整源提交哈希> <完整目标提交哈希>
```

评论发布者来自 Gitee，每个审批人在同一版本对上只计最新决定。任何一端变更后，旧评论就不适用。启用 CI 或风险审批时，门禁还会核对 Gitee 当前的原生准入状态。报告分别列出 `gitee_ci`、`risk_approval` 和 `gitee_platform`，便于定位阻塞来源。[Gitee PR 审查说明](https://help.gitee.com/enterprise/code-manage/%E4%BB%A3%E7%A0%81%E8%AF%84%E5%AE%A1/Pull%20Request/%E5%BC%80%E5%8F%91%E5%8D%8F%E4%BD%9C/%E4%BD%BF%E7%94%A8%20Pull%20Request%20%E5%8A%9F%E8%83%BD%E8%BF%9B%E8%A1%8C%E4%BB%A3%E7%A0%81%E5%AE%A1%E6%9F%A5)

需要 `cpp-contract` 时，先按下面的步骤发布指定源提交的结果。如果 Gitee 上尚未有该提交的检查记录，预检将报告 `gitee_ci` 的 `missing`。只有所有启用的必需项通过且版本仍一致，`merge_gate` 才通过。

## 阶段四第 6 步 · 发布源提交 CI

Ubuntu 服务在同仓库 PR 的固定源提交上执行 `contract` 样例构建和测试，把实际结论以 `cpp-contract` Check Run 发布到 Gitee。Gitee 要求调用者有仓库管理员权限。在运行终端设置 `GITEE_TOKEN`，使用具备检查项写入权限的令牌。[Gitee 检查门禁文档](https://help.gitee.com/base/pullrequest/ci-check)

对已有 PR 可以单独补跑。以下两条命令分别发布和读取 PR #5 当前源提交的检查结果，均无需模型密钥。

```bash
.venv/bin/python -m code_review.gitee_ci --repo . --gitee-pr 5
.venv/bin/python -m code_review --repo . --gitee-pr 5 \
  --merge-preflight --checks-profile contract --require-ci cpp-contract
```

第一条命令输出源提交、本地报告路径和 Gitee 检查项编号。第二条命令中，`gitee_ci.status` 应为 `passed`，检查项 ID 应一致。合并预检会另行检查组合提交及 Gitee 原生准入，启用风险策略时也会检查对应的版本审批。

将 `--publish-contract-ci` 加入 Webhook 服务启动命令后，新的 PR 事件会先运行并发布源提交 CI，再进入 AI 评审。Webhook 已去重的历史任务可以用上面的单次命令补跑。每次运行另存 `contract-ci.json`，包含构建和测试日志以及发布状态。发布失败时仍可运行 AI 评审，终端日志会给出 CI 失败原因。`--checks-profile contract` 仍控制评审主图内的本地检查，两项同时启用时会分别执行。

### 用 PR #4 验收自动发布

在 Ubuntu 先重启 Webhook 服务，沿用已有的 Webhook 密码、Gitee 令牌和模型密钥。

```bash
cd /home/py/langgraph-code-review
git pull --ff-only
.venv/bin/python -m code_review.gitee_webhook --repo . \
  --checks-profile contract --publish-comments --publish-contract-ci \
  --reports-dir reports/gitee-live-webhook
```

确认 Gitee Webhook 已订阅 Pull Request 事件且测试投递返回 `200`。如果临时隧道已退出，重新启动隧道并更新 Webhook URL。在另一个终端从当前远端源分支创建临时工作区，追加一条源码注释并推送。[Gitee Webhook 文档](https://help.gitee.com/webhook/how-to-add-webhook/)

```bash
(
  set -e
  cd /home/py/langgraph-code-review
  ci_branch=codex/pr-ai-repair-retest
  git fetch --no-tags origin "refs/heads/$ci_branch"
  ci_tree=$(mktemp -d)
  git worktree add --detach "$ci_tree" FETCH_HEAD
  printf '\n// Verify Check Run publication on a Gitee PR update.\n' >> "$ci_tree/label.cpp"
  git -C "$ci_tree" add -- label.cpp
  git -C "$ci_tree" -c user.name='Webhook CI Demo' -c user.email='webhook-ci@example.invalid' \
    commit -m 'Document the Gitee PR update CI smoke test'
  git -C "$ci_tree" rev-parse HEAD
  git -C "$ci_tree" push origin "HEAD:refs/heads/$ci_branch"
  git worktree remove "$ci_tree"
)
```

核对 Webhook 终端中的 `Gitee PR #4，cpp-contract success，published`。本地 `contract-ci.json` 应记录新源提交的完整哈希、两项通过的检查和 `publication.check_run_id`。在 Gitee PR 的「检查」页核对该新提交上的检查结果。这个验收由真实 PR 更新触发。

PR #4 的任务 5 曾因 Gitee 事件中的目标提交与 API 返回的当前目标提交不同而跳过。升级并重启服务后，可在 Webhook 历史中重发这条 PR 更新。日志会同时显示事件目标提交、当前目标提交及接续任务编号。接续任务按当前源、目标提交组合去重。

## 阶段四第 7 步 · 执行合并

在原有预检命令上显式追加 `--execute-merge REVIEW_JSON`。程序核对主图评审报告的 PR 与当前源、目标提交，随后重新执行组合版本构建、平台 CI 查询、版本审批和 Gitee 原生准入检查。门禁通过后调用 Gitee 的普通合并接口。使用有合并权限的 `GITEE_TOKEN`。该操作会更新 PR 的目标分支。

PR #5 已完成验收。下面保留当时运行的命令，供新测试 PR 按其编号、策略和最终主图评审报告复现。

```bash
cd /home/py/langgraph-code-review
git pull --ff-only
review=$(find reports -type f -path '*/20261112T125804Z-08860c854ec7/review.json' -print -quit)
test -f "$review" && test -f "${policy:-}" && \
  .venv/bin/python -m code_review --repo . --gitee-pr 5 \
    --merge-preflight --checks-profile contract --require-ci cpp-contract \
    --risk-policy "$policy" --execute-merge "$review"
```

以 `gitee-merge.json` 的 `status: merged` 和 `verification.status: matched` 确认合并。程序会读回 Gitee PR 及目标分支，校验实际提交的父提交和文件树。若报告为 `merge_unconfirmed`，先到 Gitee 核对状态再决定下一步。合并请求超时后也会执行读回核对。

Gitee 文档的合并接口没有预期源、目标 SHA 参数。最后一次版本查询和合并请求之间仍可能发生并发更新，合并后的 Git 校验可以发现这一差异。[Gitee 合并接口](https://gitee.com/api/v5/swagger#/Pull%20Requests/putV5ReposOwnerRepoPullsNumberMerge)

## 阶段四第 8 步 · 评审对照实验

在有 `DEEPSEEK_API_KEY` 的 Ubuntu 项目终端运行。

```bash
cd /home/py/langgraph-code-review
git pull --ff-only
.venv/bin/python -m code_review.evaluation
```

默认跑四个新增样例，覆盖免运费边界缺陷、对应修复、纯注释改动和跨文件接口回归。每个样例的两个评审模式使用同一个模型和同一对 Git 提交。单路采用原有 `--review-tools`，多 Agent 模式采用原有 `--review-pipeline` 的并行发现和投票。两种模式都可以查仓库。另加 `--suite regression` 可单独复跑此前用来调试提示词的五个历史样例。

终端每次运行显示一行状态、结果数、待定数、token 和墙钟耗时。运行目录中的 `evaluation.json` 保存固定版本、人工预期、用量及每份原始 `review.json` 的相对路径。原始报告保留提示词版本、候选、复核记录和错误。真值只写在评测清单里，不进入样例仓库或模型请求。

按报告里的触发条件和代码证据填写同目录的 `labels.json`。每条候选填该样例 `expected` 中的缺陷 ID，或填 `false_positive`、`additional_valid`。多 Agent 模式的 `candidates` 包含投票前的候选，`findings` 是投票后的确认结果。保存标注后执行以下命令。

```bash
.venv/bin/python -m code_review.evaluation --score "reports/evaluation/替换为本次运行目录名"
```

`quality.json` 区分投票前后的结果。同一缺陷的多条报告计一次检出，多余报告单独计重复。质量总表只对比两种模式均完成且标注齐全的样例，并保留未完成的运行记录。开销汇总包含各模式的实际运行，分别记录模型请求、工具调用、token 和墙钟耗时。缺失的 token 用量记为未知。这组受控样例用于观察两套工作流的行为和代价。
