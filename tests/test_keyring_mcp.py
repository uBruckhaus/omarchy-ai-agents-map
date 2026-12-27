import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import connect
import keyring_ctl
import mcp_ctl
import mcp_keyring_exec


class KeyringCtlTest(unittest.TestCase):
    def test_ref_validation_and_hostile_inputs(self):
        ref = keyring_ctl.make_ref("github", "GITHUB_TOKEN")
        self.assertEqual(ref, "keyring://ai-agents-map/github/GITHUB_TOKEN")
        self.assertTrue(keyring_ctl.is_ref(ref))
        self.assertEqual(keyring_ctl.parse_ref(ref), ("github", "GITHUB_TOKEN"))

        for bad in ("$(id)", "a/b", "a b", "a\nb", "../etc", ""):
            with self.assertRaises(ValueError):
                keyring_ctl.make_ref(bad, "entry")
            with self.assertRaises(ValueError):
                keyring_ctl.make_ref("github", bad)
            self.assertFalse(keyring_ctl.is_ref(f"keyring://ai-agents-map/{bad}/entry"))

    def test_missing_dbus_or_secret_tool_gives_clear_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("shutil.which", return_value="/usr/bin/secret-tool"):
                with self.assertRaises(keyring_ctl.KeyringError) as ctx:
                    keyring_ctl.lookup("keyring://ai-agents-map/github/GITHUB_TOKEN")
                self.assertIn("D-Bus", str(ctx.exception))

        with mock.patch("shutil.which", return_value=None):
            with self.assertRaises(keyring_ctl.KeyringError) as ctx:
                keyring_ctl.lookup("keyring://ai-agents-map/github/GITHUB_TOKEN")
            self.assertIn("secret-tool", str(ctx.exception))

    def test_timeout_gives_clear_error(self):
        with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/bus"}):
            with mock.patch("shutil.which", return_value="/usr/bin/secret-tool"):
                with mock.patch.object(keyring_ctl, "_run_bounded", side_effect=subprocess.TimeoutExpired("secret-tool", 5)):
                    with self.assertRaises(keyring_ctl.KeyringError) as ctx:
                        keyring_ctl.lookup("keyring://ai-agents-map/github/GITHUB_TOKEN")
                    self.assertIn("timed out", str(ctx.exception))

    def test_parse_search_output_ignores_secret_lines(self):
        sample = """[/org/freedesktop/secrets/collection/login/1]
label = AI Agents Map: firecrawl/FIRECRAWL_API_KEY
secret = fc-super-secret-value-never-returned
attribute.service = ai-agents-map
attribute.provider = firecrawl
attribute.entry = FIRECRAWL_API_KEY
"""
        entries = keyring_ctl._parse_search_output(sample)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["ref"], "keyring://ai-agents-map/firecrawl/FIRECRAWL_API_KEY")
        self.assertNotIn("fc-super-secret-value-never-returned", repr(entries))


class McpKeyringPlanTest(unittest.TestCase):
    def test_stdio_uses_wrapper_tier_and_keeps_secret_off_disk(self):
        ref = "keyring://ai-agents-map/firecrawl/FIRECRAWL_API_KEY"
        entry = {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "firecrawl-mcp"],
            "env": {"FIRECRAWL_API_KEY": ref, "PLAIN": "ok"},
            "url": "",
            "headers": {},
        }
        self.assertEqual(mcp_ctl.keyring_tier("claude", entry), "wrapper")

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            with mock.patch.object(mcp_ctl, "HOME", fake_home):
                p = mcp_ctl.plan("claude", "firecrawl", entry=entry)
                self.assertEqual(len(p.changes), 1)
                written = p.changes[0].new
                self.assertIn("mcp_keyring_exec.py", written)
                self.assertIn(f"FIRECRAWL_API_KEY={ref}", written)
                self.assertNotIn("fc-secret", written)
                diff = p.diff()
                self.assertIn(ref, diff)

                backup = connect.apply(p, backup_root=fake_home / "backups")
                self.assertTrue((fake_home / ".claude.json").exists())
                connect.undo(backup)

    def test_http_remote_with_keyring_ref_is_unsupported(self):
        ref = "keyring://ai-agents-map/github/GITHUB_TOKEN"
        entry = {
            "transport": "http",
            "command": "",
            "args": [],
            "env": {},
            "url": "https://api.githubcopilot.com/mcp/",
            "headers": {"Authorization": ref},
        }
        self.assertEqual(mcp_ctl.keyring_tier("claude", entry), "unsupported")
        with self.assertRaises(ValueError):
            mcp_ctl.plan("claude", "github", entry=entry)

    def test_embedded_bearer_keyring_ref_is_detected_and_rejected(self):
        ref = "keyring://ai-agents-map/github/GITHUB_TOKEN"
        entry = {
            "transport": "http",
            "command": "",
            "args": [],
            "env": {},
            "url": "https://api.githubcopilot.com/mcp/",
            "headers": {"Authorization": f"Bearer {ref}"},
        }
        self.assertTrue(keyring_ctl.has_refs(entry))
        self.assertEqual(mcp_ctl.keyring_tier("claude", entry), "unsupported")
        with self.assertRaises(ValueError):
            mcp_ctl.plan("claude", "github", entry=entry)

    def test_migrating_plaintext_server_masks_old_secret_in_diff(self):
        old_secret = "fc-old-plaintext-secret"
        new_ref = "keyring://ai-agents-map/firecrawl/FIRECRAWL_API_KEY"
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            import json
            (fake_home / ".claude.json").write_text(json.dumps({
                "mcpServers": {
                    "firecrawl": {
                        "type": "stdio",
                        "command": "npx",
                        "args": ["-y", "firecrawl-mcp"],
                        "env": {"FIRECRAWL_API_KEY": old_secret},
                    }
                }
            }) + "\n")
            entry = {
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "firecrawl-mcp"],
                "env": {"FIRECRAWL_API_KEY": new_ref},
                "url": "",
                "headers": {},
            }
            with mock.patch.object(mcp_ctl, "HOME", fake_home):
                p = mcp_ctl.plan("claude", "firecrawl", entry=entry)
                diff = p.diff()
                self.assertNotIn(old_secret, diff)
                self.assertIn(new_ref, diff)

    def test_registry_defaults_strip_keyring_refs(self):
        import mcp_registry
        needs = mcp_registry._needs_env([
            {"name": "GITHUB_TOKEN", "isSecret": True, "default": "keyring://ai-agents-map/github/GITHUB_TOKEN"}
        ])
        self.assertEqual(needs[0].value, "")

    def test_resolve_entry_requires_explicit_approval(self):
        entry = {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "firecrawl-mcp"],
            "env": {"FIRECRAWL_API_KEY": "keyring://ai-agents-map/firecrawl/FIRECRAWL_API_KEY"},
            "url": "",
            "headers": {},
        }
        with self.assertRaises(keyring_ctl.KeyringError):
            keyring_ctl.resolve_entry(entry)
        with self.assertRaises(keyring_ctl.KeyringError):
            keyring_ctl.resolve_entry(entry, approved_refs=set())

    def test_list_entries_parses_stderr_attributes(self):
        stderr_sample = (
            "[/org/freedesktop/secrets/collection/login/1]\n"
            "label = AI Agents Map: github/GITHUB_TOKEN\n"
            "attribute.service = ai-agents-map\n"
            "attribute.provider = github\n"
            "attribute.entry = GITHUB_TOKEN\n"
        )
        with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/bus"}):
            with mock.patch("shutil.which", return_value="/usr/bin/secret-tool"):
                with mock.patch.object(keyring_ctl, "_run_bounded", return_value=(0, "secret = hidden\n", stderr_sample)):
                    entries = keyring_ctl.list_entries()
                    self.assertEqual(len(entries), 1)
                    self.assertEqual(entries[0]["ref"], "keyring://ai-agents-map/github/GITHUB_TOKEN")


class McpKeyringExecTest(unittest.TestCase):
    def test_wrapper_injects_env_into_child_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            fake_tool = bin_dir / "secret-tool"
            fake_tool.write_text("#!/bin/sh\necho 'top-secret-token'\n")
            fake_tool.chmod(0o755)

            target = Path(tmp) / "print_env.py"
            target.write_text("import os, sys; print(os.environ.get('GITHUB_TOKEN', ''))\n")

            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/fake-bus",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(mcp_keyring_exec, "_find_secret_tool", return_value=str(fake_tool)):
                    with mock.patch("os.execvpe") as exec_mock:
                        with self.assertRaises(SystemExit) if False else mock.patch.object(mcp_keyring_exec, "SERVICE", "ai-agents-map"):
                            mcp_keyring_exec.main([
                                "--ref", "GITHUB_TOKEN=keyring://ai-agents-map/github/GITHUB_TOKEN",
                                "--", sys.executable, str(target),
                            ])
                        exec_mock.assert_called_once()
                        self.assertEqual(exec_mock.call_args.args[2]["GITHUB_TOKEN"], "top-secret-token")


if __name__ == "__main__":
    unittest.main()
