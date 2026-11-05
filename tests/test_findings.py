"""纯离线验证结构和证据定位，不代表真实模型审查质量。"""

from copy import deepcopy
import json
import unittest

from code_review.findings import MAX_RESPONSE_BYTES, validate_response
from demo_fixture import BASE_SOURCE


class FindingsTests(unittest.TestCase):
    def setUp(self) -> None:
        """构造人工候选和最小证据快照，不请求模型。"""
        self._context = {
            "changed_files": [{"status": "M", "path": "read_value.cpp"}],
            "source_context": [{
                "path": "read_value.cpp", "base_content": BASE_SOURCE,
                "head_content": BASE_SOURCE.replace("index >=", "index >"),
            }],
        }
        self._candidate = {
            "title": "相等边界未拦截", "path": "read_value.cpp", "start_line": 6, "end_line": 6,
            "severity": "high", "origin": "introduced", "trigger": "index 等于 size",
            "impact": "越界访问，行为未定义", "evidence": "if (index > values.size()) {",
            "suggested_fix": "恢复 >= 判断",
        }
    # setUp：准备人工编写的候选和固定源码，用于离线校验。

    def _validate(self, *candidates: dict) -> dict:
        """将测试候选编码为 JSON 后送入校验器。"""
        return validate_response(json.dumps({"findings": list(candidates)}), self._context)
    # _validate：按真实输出格式封装测试候选并调用校验器。

    def test_valid_candidate_preserves_original(self) -> None:
        """通过定位检查仍标为未复核，且原始候选不被添加字段。"""
        result = self._validate(self._candidate)
        self.assertEqual(result["validation_status"], "validated")
        self.assertEqual(result["candidate_findings"], [self._candidate])
        self.assertEqual(result["findings"][0]["verification_status"], "unverified")
        self.assertEqual(result["findings"][0]["id"], "F0001")
        result["findings"][0]["title"] = "changed"
        self.assertEqual(result["candidate_findings"][0]["title"], self._candidate["title"])
    # test_valid_candidate_preserves_original：验证未复核标记与原始候选隔离。

    def test_empty_success_differs_from_invalid_output(self) -> None:
        """合法空列表与不可解析输出具有不同状态和候选值。"""
        valid = self._validate()
        invalid = validate_response("not json", self._context)
        self.assertEqual(valid["validation_status"], "validated")
        self.assertEqual(valid["candidate_findings"], [])
        self.assertEqual(invalid["validation_status"], "invalid_output")
        self.assertIsNone(invalid["candidate_findings"])
        self.assertTrue(invalid["validation_errors"])
    # test_empty_success_differs_from_invalid_output：验证成功零候选不等同于输出解析失败。

    def test_bad_envelopes_and_duplicate_keys(self) -> None:
        """拒绝错误顶层、重复键、非标准常量及代码围栏。"""
        cases = ["[]", "null", '{}', '{"findings":{}}', '{"findings":[],"summary":"ok"}',
                 '{"findings":[],"findings":[]}', '{"findings":[NaN]}', '```json\n{"findings":[]}\n```']
        for raw in cases:
            with self.subTest(raw=raw):
                self.assertEqual(validate_response(raw, self._context)["validation_status"], "invalid_output")
    # test_bad_envelopes_and_duplicate_keys：验证不自动修补或悄悄接受不合约输出。

    def test_fields_enums_and_types(self) -> None:
        """缺字段、未知字段、空字符串、错类型和非法枚举都保留为错误。"""
        missing = deepcopy(self._candidate)
        del missing["trigger"]
        cases = [missing, {**self._candidate, "verified": True}, {**self._candidate, "title": " "},
                 {**self._candidate, "severity": "critical"}, {**self._candidate, "origin": "new"},
                 {**self._candidate, "start_line": True}, {**self._candidate, "start_line": "6"}, 1]
        for candidate in cases:
            with self.subTest(candidate=candidate):
                result = self._validate(candidate)
                self.assertEqual(result["validation_status"], "incomplete")
                self.assertEqual(result["findings"], [])
                self.assertEqual(result["candidate_findings"], [candidate])
    # test_fields_enums_and_types：验证候选字段约束并保留非法候选。

    def test_unknown_path_invalid_lines_and_wrong_evidence(self) -> None:
        """不能引用未收集文件、越界位置、错误行或旧版本证据。"""
        cases = [
            {"path": "other.cpp"}, {"path": "../read_value.cpp"},
            {"start_line": 0}, {"end_line": 999}, {"start_line": 7, "end_line": 6},
            {"start_line": 7, "end_line": 7}, {"evidence": "index >= values.size()"},
        ]
        for change in cases:
            with self.subTest(change=change):
                self.assertEqual(self._validate({**self._candidate, **change})["validation_status"], "incomplete")
    # test_unknown_path_invalid_lines_and_wrong_evidence：验证路径、head 行号和证据必须对应。

    def test_deleted_file_is_not_head_location(self) -> None:
        """删除文件不能伪造 head 定位。"""
        self._context["source_context"][0]["head_content"] = None
        result = self._validate(self._candidate)
        self.assertEqual(result["validation_status"], "incomplete")
        self.assertIn("文件已删除", result["validation_errors"][0]["message"])
    # test_deleted_file_is_not_head_location：验证首版拒绝仅有 base 的文件定位。

    def test_mixed_candidates_keep_valid_subset_and_errors(self) -> None:
        """部分有效时保留可用候选和被拒原因，但整轮不能标完整。"""
        invalid = {**self._candidate, "start_line": 0}
        result = self._validate(invalid, self._candidate)
        self.assertEqual(result["validation_status"], "incomplete")
        self.assertEqual(result["findings"][0]["id"], "F0002")
        self.assertEqual(result["validation_errors"][0]["candidate_index"], 0)
        self.assertEqual(len(result["candidate_findings"]), 2)
    # test_mixed_candidates_keep_valid_subset_and_errors：验证部分通过时不丢弃原始问题或错误信息。

    def test_response_limits_do_not_truncate(self) -> None:
        """超限明确失败，不截断后伪装成完整结果。"""
        result = validate_response(" " * (MAX_RESPONSE_BYTES + 1), self._context)
        self.assertEqual(result["validation_status"], "invalid_output")
        many = self._validate(*([self._candidate] * 51))
        self.assertEqual(many["validation_status"], "invalid_output")
        self.assertEqual(len(many["candidate_findings"]), 51)
    # test_response_limits_do_not_truncate：验证响应长度和候选数量限制。

    def test_multiline_crlf_evidence(self) -> None:
        """跨行证据允许 CRLF 与 LF 行尾差异。"""
        candidate = {**self._candidate, "end_line": 7,
                     "evidence": "if (index > values.size()) {\r\n        return false;"}
        self.assertEqual(self._validate(candidate)["validation_status"], "validated")
    # test_multiline_crlf_evidence：验证多行证据的行尾兼容。


if __name__ == "__main__":
    unittest.main()
