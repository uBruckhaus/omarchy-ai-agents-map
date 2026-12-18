import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import project_usage  # noqa: E402


class ProjectUsageTest(unittest.TestCase):
    def test_parses_claude_and_codex_and_estimates_known_models(self):
        claude_line = json.dumps({
            "type": "result",
            "total_cost_usd": 0.042,
            "usage": {"input_tokens": 1000, "cache_read_input_tokens": 200, "output_tokens": 150},
        })
        parsed = project_usage.parse_usage(claude_line, "claude")
        self.assertEqual(parsed["input_tokens"], 1000)
        self.assertEqual(parsed["cached_tokens"], 200)
        self.assertEqual(parsed["output_tokens"], 150)
        self.assertAlmostEqual(parsed["cost_usd"], 0.042)

        codex_line = json.dumps({
            "model": "gpt-5.3-codex",
            "usage": {"input_tokens": 1200, "cached_input_tokens": 200, "output_tokens": 500},
        })
        parsed2 = project_usage.parse_usage(codex_line, "codex")
        self.assertEqual(parsed2["input_tokens"], 1000)
        self.assertEqual(parsed2["cached_tokens"], 200)
        self.assertGreater(parsed2["cost_usd"], 0.0)

        tokens, spent = project_usage.accumulate_usage({"input": 10, "cached": 0, "output": 5}, 0.1, parsed)
        self.assertEqual(tokens, {"input": 1010, "cached": 200, "output": 155})
        self.assertAlmostEqual(spent, 0.142)


if __name__ == "__main__":
    unittest.main()
