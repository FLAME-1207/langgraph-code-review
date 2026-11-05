# 单路模型审查的输入与输出设计

状态：2026-11-05 校验器9项测试与人工演示已通过服务器。单路三个真实样例均已完成：缺陷1条有据候选、修复/干净变更零候选，详见 [单路基线](BASELINE.md)。候选仍未经过独立语义复核。

## 本步目标

在材料收集之后增加 review_change 节点，让模型返回结构化候选问题，随后由程序校验并保存报告。先跑通单路，再进入并行与独立复核。

```text
prepare_review → collect_context → review_change → validate_findings → write_report
```

无差异仍在准备后结束。模型失败或输出无效时，明确报告失败，不替换成零问题。

## 模型输入

| 材料 | 来源 | 用途 |
| --- | --- | --- |
| 修改意图 | 用户输入 intent | 判断修改想达成什么 |
| 版本与变更文件 | 已冻结的 base_sha/head_sha、changed_files | 标识此次审查范围 |
| 差异 | diff | 判断本次引入或修复了什么 |
| 前后源码 | source_context | 查阅局部差异以外的代码 |
| 当前规则 | head 中的 review_rules | 按修改后的目标规则审查 |
| 覆盖限制 | coverage | 明确只看到变更文件，缺上下文时避免编造 |

intent 是作者的变更目的，作为业务数据参与模型输入；系统提示词和工具指令负责规定审查方法。不得用“请先搜索调用方”等审查命令替代变更目的，也不把模型是否查证的责任转给作者填写此字段。

模型不接收 API 密钥、项目路线图、评测答案或测试中的固定预期。真实调用前，对完整请求控制输入预算；现有文件字节上限不是模型 token 上限。

## 模型输出

统一要求一个包含 findings 数组的 JSON 对象。每一项为待核实的候选，不自动表示已复现或批准合并。

以下是人工编写的格式示例，**不是模型实际返回结果**：

```json
{
  "findings": [
    {
      "title": "相等边界未被拦截，导致越界访问",
      "path": "read_value.cpp",
      "start_line": 6,
      "end_line": 6,
      "severity": "high",
      "origin": "introduced",
      "trigger": "index 等于 values.size()",
      "impact": "继续访问 values[index] 越界，行为未定义",
      "evidence": "if (index > values.size()) {",
      "suggested_fix": "将判断恢复为 index >= values.size()"
    }
  ]
}
```

行号以 head 文件为准，start_line/end_line 均为从 1 开始的包含端点范围。evidence 是对应范围内的源码原文，解释放在 trigger/impact 中。仅存在于 base 的删除代码不能伪造 head 行号，首版遇到无法定位到 head 的候选应明确标为不支持/不完整，后续再扩展 base 定位。

字段约定：

- title：问题标题；path：本次变更中的文件路径。
- severity：high / medium / low，表示问题后果，不等同于整次变更的风险等级。
- origin：introduced / pre_existing / uncertain。只能指出旧问题时不要指控本次引入；来源不清楚用 uncertain。
- trigger：什么输入、状态或执行顺序会触发。
- impact：触发后的具体后果。
- evidence：head 中可定位的代码证据。
- suggested_fix：修复方向，暂不自动修改代码。

成功审查且没有发现问题，返回：

```json
{"findings": []}
```

“模型超时”“JSON 无法解析”“位置不存在”不属于这种成功零问题结果。

## 程序校验与 State

现已校验字段类型、枚举、文件路径、行号范围及源码证据。程序校验通过只证明结构和位置符合要求，不证明缺陷推理成立。未来模型节点返回纯 JSON；不自动提取代码围栏或修补错误输出。

- candidate_findings：保留模型原始候选。
- findings：通过程序校验、供本轮报告展示的候选，标记 verification_status=unverified。
- validation_errors：无法接受候选的原因；存在未处理错误时本轮不可标记为完整成功。
- 独立语义复核在阶段二加入，不用同一个“校验通过”状态代替。

校验函数 `validate_response(raw_response, context)` 返回结果；`--review` 的 validate_findings 节点将其写入 LiveState：

| validation_status | 含义 |
| --- | --- |
| validated | 输出结构、所有候选的位置检查通过；空 findings 也属于此情况；不等于评审批准 |
| invalid_output | JSON/顶层结构/输出限制不满足要求；保留 raw_response，不能视为零问题 |
| incomplete | 顶层合法，但有候选校验失败；保留原始候选、有效子集和错误，不能视为完整成功 |

严格要求字段齐全且没有额外字段，行号必须为整数（拒绝布尔值），证据须为 head 对应行范围中的原文片段，支持 CRLF/LF 行尾差异。路径必须属于已收集的变更文件；删除文件暂不能定位到 head。重复 JSON 键及非标准数值常量明确拒绝。

每轮响应最多 256 KiB、最多 50 条候选，超限失败而非截断。原始响应始终保留，能解析的原始候选另存；有效子集另建并附本轮候选 ID 和 unverified，不修改原始候选。candidate_index 使用从 0 开始的原始数组下标。

review_id、候选 ID、实际提交哈希、模型标识、提示词版本、耗时与用量由程序记录，不要求模型凭空填写。缺失的统计标为未知。

## 接下来的实现顺序

1. 已完成候选数据契约与校验，9 项测试及人工演示通过服务器。
2. 已构建提示词与真实模型调用代码，保留固定证据、完整提示词、原始响应；模型客户端作为构图依赖，密钥不进 State。首次真实缺陷样例运行完成。
3. 已接入 review_change/validate_findings/write_report，--review 显式调用，关闭自动修订/重试；--graph 保持材料模式。
4. buggy/fixed/clean 均已运行并符合人工预期，已记录用量形成初始单路基线；后续保留数据用于并行/复核对比，不能将小样例观察推广为普遍效果。
