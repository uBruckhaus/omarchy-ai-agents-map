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

    def test_forward_usage_to_ai_journal(self):
        import tempfile
        self.assertFalse(project_usage.forward_usage_to_ai_journal(
            agent="claude",
            title="Empty",
            delta={"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
            binary="/nonexistent/bin/maprisma-ai-monitor-mcp",
        ))

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "captured.json"
            fake_bin = Path(tmp) / "fake_mcp.py"
            fake_bin.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, pathlib\n"
                f"pathlib.Path({str(out_file)!r}).write_text(sys.stdin.read())\n",
                encoding="utf-8",
            )
            fake_bin.chmod(0o755)
            # Empty/zero-cost delta must NOT invoke even a working binary.
            self.assertFalse(project_usage.forward_usage_to_ai_journal(
                agent="claude",
                title="Empty",
                delta={"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
                binary=str(fake_bin),
            ))
            self.assertFalse(out_file.exists())

            # Cached tokens are added to input_tokens, and has_cost=False sends cost_usd=None.
            ok = project_usage.forward_usage_to_ai_journal(
                agent="claude",
                title="Project: coder",
                topic="Project",
                model="claude-sonnet",
                started_at=1789999900,
                ended_at=1790000000,
                delta={
                    "input_tokens": 500,
                    "cached_tokens": 250,
                    "output_tokens": 120,
                    "cost_usd": 0.0,
                    "has_cost": False,
                },
                binary=str(fake_bin),
            )
            self.assertTrue(ok)
            captured = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(captured["agent"], "claude")
            self.assertEqual(captured["topic"], "Project")
            self.assertEqual(captured["started_at"], 1789999900)
            self.assertEqual(captured["input_tokens"], 750)
            self.assertEqual(captured["output_tokens"], 120)
            self.assertIsNone(captured["cost_usd"])

            # Non-zero reported cost is forwarded.
            ok2 = project_usage.forward_usage_to_ai_journal(
                agent="claude",
                title="Project: coder",
                topic="Project",
                model="claude-sonnet",
                ended_at=1790000000,
                delta={"input_tokens": 500, "output_tokens": 120, "cost_usd": 0.01, "has_cost": True},
                binary=str(fake_bin),
            )
            self.assertTrue(ok2)
            captured2 = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertAlmostEqual(captured2["cost_usd"], 0.01)


if __name__ == "__main__":
    unittest.main()
