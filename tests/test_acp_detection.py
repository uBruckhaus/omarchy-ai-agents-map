import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import acp_detection  # noqa: E402
import harnesses  # noqa: E402


class AcpDetectionTest(unittest.TestCase):
    def test_built_in_adapters_fail_closed_for_project_mode(self):
        for cmd in ("claude", "codex", "gemini", "opencode"):
            h = harnesses.get(cmd)
            info = acp_detection.detect_agent_acp(cmd, h, installed=True, which=lambda name: f"/usr/bin/{name}")
            self.assertTrue(info["supported"])
            self.assertTrue(info["ready"])
            self.assertFalse(info["project_ready"])
            self.assertEqual(info["protocol_version"], 1)

    def test_companion_missing_marks_not_ready(self):
        h = harnesses.get("claude")
        info = acp_detection.detect_agent_acp(
            "claude", h, installed=True,
            which=lambda name: None if name == "claude-agent-acp" else f"/usr/bin/{name}",
        )
        self.assertTrue(info["supported"])
        self.assertFalse(info["ready"])
        self.assertFalse(info["companion_installed"])

    def test_detect_acp_clients_reads_zed_and_rejects_symlinks_and_oversized(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            zed_dir = home / ".config/zed"
            zed_dir.mkdir(parents=True)
            (zed_dir / "settings.json").write_text(json.dumps({"agent_servers": {"claude": {"command": "claude-agent-acp"}}}))

            nvim_ext = home / ".local/share/nvim/lazy/avante.nvim"
            nvim_ext.mkdir(parents=True)

            # Symlinked VS Code settings must be ignored safely
            secret = home / "secret.json"
            secret.write_text('{"acp": true}')
            code_dir = home / ".config/Code/User"
            code_dir.mkdir(parents=True)
            (code_dir / "settings.json").symlink_to(secret)

            # Oversized Cursor settings (>256 KiB) must be rejected without crashing
            cursor_dir = home / ".config/Cursor/User"
            cursor_dir.mkdir(parents=True)
            (cursor_dir / "settings.json").write_text('{"acp": ' + ("1" * (acp_detection.MAX_CONFIG_BYTES + 64)) + "}")

            clients = {c["id"]: c for c in acp_detection.detect_acp_clients(home=home, which=lambda _n: None)}
            self.assertTrue(clients["zed"]["acp_configured"])
            self.assertTrue(clients["neovim"]["acp_configured"])
            self.assertNotIn("vscode", clients)
            self.assertNotIn("cursor", clients)

    def test_credential_files_never_read(self):
        with tempfile.TemporaryDirectory() as td:
            cred = Path(td) / "auth.json"
            cred.write_text('{"secret": "tok"}')
            self.assertIsNone(acp_detection._safe_read_text(cred, os.getuid()))


if __name__ == "__main__":
    unittest.main()
