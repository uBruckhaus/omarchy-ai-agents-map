"""Regression tests for Pi models-store.json (Radius & Google AI Ultra)."""

import json
import tempfile
import unittest
from pathlib import Path

import agent_details as ad
import agent_readers
import adapters.pi as pi_adapter
import online_models
import providers


class TestPiRadiusModelsStore(unittest.TestCase):
    def test_models_store_providers_and_corrupt_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            pi_dir = home / ".pi" / "agent"
            pi_dir.mkdir(parents=True)
            (pi_dir / "settings.json").write_text(
                json.dumps({"defaultProvider": "llama-local", "defaultModel": "Qwen4-35B"})
            )
            (pi_dir / "models.json").write_text(
                json.dumps({
                    "providers": {
                        "llama-local": {
                            "baseUrl": "http://127.0.0.1:8080/v1",
                            "models": [{"id": "Qwen4-35B"}],
                        }
                    }
                })
            )
            (pi_dir / "models-store.json").write_text(
                json.dumps({
                    "radius": {"models": [{"id": f"gpt-6.{i}-sol"} for i in range(1, 15)]},
                    "google-ai-ultra": {"models": [{"id": "gemini-4-neon"}]},
                })
            )

            # Provider names map consistently for graph and switcher.
            names = providers.online_names()
            self.assertEqual(names["radius"], "Radius")
            self.assertEqual(names["google-ai-ultra"], "Google")

            # models_choices returns both models.json and models-store.json entries.
            choices = pi_adapter.models_choices(home=home)
            self.assertIn("llama-local/Qwen4-35B", choices)
            self.assertIn("radius/gpt-6.1-sol", choices)
            self.assertIn("google-ai-ultra/gemini-4-neon", choices)

            # online_models.target resolves google-ai-ultra under Google and radius under Radius.
            self.assertEqual(
                online_models.target("pi", "Radius", "gpt-6.1-sol", home=home),
                "radius/gpt-6.1-sol",
            )
            self.assertEqual(
                online_models.target("pi", "Google", "gemini-4-neon", home=home),
                "google-ai-ultra/gemini-4-neon",
            )

            # agent_readers lists radius and google-ai-ultra in Details.providers.
            details = ad.Details()
            agent_readers.pi_like(pi_dir, details)
            by_name = {p.name: p for p in details.providers}
            self.assertIn("radius", by_name)
            self.assertEqual(by_name["radius"].models, 14)
            self.assertIn("google-ai-ultra", by_name)

            # Corrupt models-store.json must not drop valid models.json choices.
            (pi_dir / "models-store.json").write_text("{corrupt-json")
            choices_after = pi_adapter.models_choices(home=home)
            self.assertIn("llama-local/Qwen4-35B", choices_after)

            # Corrupt models.json + malformed provider entry must not block valid models-store.json entries.
            (pi_dir / "models.json").write_text("{corrupt-models-json")
            (pi_dir / "models-store.json").write_text(
                json.dumps({
                    "broken": {"models": 42},
                    "radius": {"models": [{"id": "gpt-6.2-sol"}]},
                })
            )
            choices_store_only = pi_adapter.models_choices(home=home)
            self.assertIn("radius/gpt-6.2-sol", choices_store_only)


if __name__ == "__main__":
    unittest.main()
