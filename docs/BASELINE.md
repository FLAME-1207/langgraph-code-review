# 单路审查基线记录

最后更新：2026-11-05。当前只有一次真实模型运行，不据此计算通用准确率或宣称质量提升。

## 样例与状态

| 样例 | 比较 | 人工预期 | 实际结果 | 状态 |
| --- | --- | --- | --- | --- |
| 引入缺陷 | base→buggy | 指出 index == size 时的越界 | 1 条候选，定位与触发条件正确，人工核对有据 | 已运行 |
| 修复缺陷 | buggy→fixed | 不继续报告已修复的相等边界问题 | 待运行 | 待验证 |
| 干净变更 | fixed→clean | 仅注释变化，不应凭空提出实质缺陷 | 待运行 | 待验证 |

这三个受控样例首先验证流程与基本误报行为，不代表覆盖实际 C++ 仓库的缺陷分布。发现额外问题时逐条人工核对，不强制把模型结果改成预期。

## 运行 B001：首次真实缺陷审查

证据来源：用户于 2026-11-05 回传服务器 --review 的完整终端摘要；本记录没有复制或读取服务器上的原始报告文件。

| 字段 | 观察值 |
| --- | --- |
| 实现版本 | 本次交付版本为 9b63e00；未单独回传运行时 git rev-parse HEAD |
| 模型 / 提示词 | deepseek-flash / single-review-v1（交付代码中的提示词版本） |
| review_id | 20261105T081818Z-6ee0d0bb24fa |
| base_sha | 5ee5553328b22d678bcd01d48ca5e9eadd5812bf（此前同一服务器样例已回传） |
| head_sha | a072be154715f3684ac5e8f8de08089ec1bf5830（此前同一服务器样例已回传） |
| 流程 / 校验 / 结束原因 | completed / validated / stop |
| 调用尝试数 | 1 |
| 输入 / 输出 / 总 token | 1025 / 222 / 1247 |
| 模型调用耗时 | 2.066 秒，不是整个图的总耗时 |
| 候选数 | 1，F0001，high，introduced |
| 校验错误 / 流程错误 | 均为空 |
| 自动复核标记 | unverified，独立复核尚未实现 |

服务器运行目录：`/home/py/langgraph-code-review/reports/20261105T081818Z-6ee0d0bb24fa`，终端返回 review.json 与 review.md 路径；请保留该目录，不重复运行以覆盖或替代本次基线。

### 人工核对

- 位置：read_value.cpp 的 head 第 6–9 行，覆盖 `if (index > values.size())` 和 `out = values[index]`。
- 触发：index 恰好等于 size，包括空 vector 的 index=0。
- 推理：判断为假而继续下标访问，访问位置不属于有效元素范围，行为未定义。
- 来源：从 >= 改为 > 引入该路径，introduced 与差异一致。
- 修复方向：恢复 >=，与接口约定一致。

本次候选有代码依据；越界是未定义行为，不能保证每次崩溃或继续写入 out。没有执行 C++/ASAN，也没有独立复核 Agent。人工记录不会把原报告中的 unverified 擅自改为 confirmed。

## 下一步：两个真实对照

复用已有 .venv、样例和当前终端导出的密钥，无需重装依赖或重复运行 B001。每条命令最多一次请求，合计最多两次；关闭自动重试。

```bash
cd /home/py/langgraph-code-review
.venv/bin/python -m code_review --repo data/demo_repo --base buggy --head fixed --intent "修复边界判断" --review
.venv/bin/python -m code_review --repo data/demo_repo --base fixed --head clean --intent "改善函数说明注释" --review
```

观察 status/validation_status、findings、usage 和 report_paths。预期正常完成且无实质问题；若出现候选或失败，保留摘要和报告再分析，不重复调用直到得到零问题。

完整服务器 36 项测试的输出尚未回传，不能从一次模型成功调用反推为全部测试通过；该项仍单独记录在路线图。
