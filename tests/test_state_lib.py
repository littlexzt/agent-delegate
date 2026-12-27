"""state_lib 模型匹配与状态工具测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import state_lib as sl  # noqa: E402

CODEBUDDY_MODELS = [
    {"id": "hy4.1-flash", "name": ""},
    {"id": "hy4.1-flash-paid", "name": ""},
    {"id": "deepseek-v4.1-flash", "name": ""},
    {"id": "kimi-k3.2-flash", "name": ""},
]
DOUBAO_MODELS = [
    {"id": "9", "name": "Auto"},
    {"id": "person-deepseek-v4-1-flash-261017", "name": "DeepSeek V4.1 Flash"},
    {"id": "person-deepseek-v4-pro-ga-260813", "name": "DeepSeek V4 Pro"},
    {"id": "person-kimi-k3-2-flash", "name": "Kimi K3.2 Flash"},
    {"id": "person-qwen4-max", "name": "Qwen 4 Max"},
]


class ModelResolutionTestCase(unittest.TestCase):
    def test_exact_match(self) -> None:
        found = sl.match_model("hy4.1-flash", CODEBUDDY_MODELS)
        self.assertEqual(found["resolved"], "hy4.1-flash")
        self.assertEqual(found["match"], "exact")

    def test_fuzzy_matches_non_paid(self) -> None:
        found = sl.match_model("deepseek-flash-4.1", CODEBUDDY_MODELS)
        self.assertEqual(found["resolved"], "deepseek-v4.1-flash")
        self.assertNotIn("paid", found["resolved"])

    def test_doubao_preference_chain(self) -> None:
        found = sl.resolve_default_model(
            ["deepseek-flash-4.1-1214", "deepseek-flash-4.1"],
            ["deepseek", "flash"],
            DOUBAO_MODELS,
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["resolved"], "person-deepseek-v4-1-flash-261017")
        self.assertEqual(found["match"], "preference:deepseek-flash-4.1")

    def test_fallback_keywords(self) -> None:
        found = sl.resolve_default_model(["no-such-model"], ["deepseek", "flash"], DOUBAO_MODELS)
        self.assertIsNotNone(found)
        self.assertEqual(found["resolved"], "person-deepseek-v4-1-flash-261017")

    def test_role_model_precedence(self) -> None:
        role_found = sl.resolve_role_model("research", {"research": "hy4.1-flash"}, {}, CODEBUDDY_MODELS)
        self.assertEqual(role_found["resolved"], "hy4.1-flash")
        self.assertEqual(role_found["match"], "role:research")

        default_found = sl.resolve_role_model(
            "coding",
            {"research": "hy4.1-flash"},
            {"model_preference": ["deepseek-flash-4.1"]},
            CODEBUDDY_MODELS,
        )
        self.assertEqual(default_found["resolved"], "deepseek-v4.1-flash")
        self.assertEqual(default_found["match"], "state_default")

    def test_no_match_returns_none(self) -> None:
        self.assertIsNone(sl.match_model("qwen4-max", CODEBUDDY_MODELS))


if __name__ == "__main__":
    unittest.main(verbosity=2)
