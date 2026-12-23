"""Unit tests for Phase 1 hardening and Projects permission engine upgrades."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

import acp_client
import acp_permissions
import project_access
import project_git


class SafeCommandAndBrokerTest(unittest.TestCase):
    def test_safe_command_rejects_flag_override_bypasses(self):
        self.assertTrue(acp_permissions._is_known_safe_command("cargo test"))
        self.assertTrue(acp_permissions._is_known_safe_command("pytest tests/test_foo.py"))
        self.assertTrue(acp_permissions._is_known_safe_command("git diff HEAD"))
        # Flag-override bypasses must NOT be auto-approved
        self.assertFalse(acp_permissions._is_known_safe_command("make -f /tmp/evil.mk"))
        self.assertFalse(acp_permissions._is_known_safe_command("make --file=/tmp/evil.mk"))
        self.assertFalse(acp_permissions._is_known_safe_command("make -C /tmp"))
        self.assertFalse(acp_permissions._is_known_safe_command("git diff --output=/tmp/leak"))
        self.assertFalse(acp_permissions._is_known_safe_command("git -c core.sshCommand=evil status"))
        self.assertFalse(acp_permissions._is_known_safe_command("git status > /tmp/out"))

    def test_autonomous_escalation_and_extra_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            extra = Path(tmp) / "companion"
            outside = Path(tmp) / "secret"
            for d in (proj, extra, outside):
                d.mkdir()
            opts = [{"kind": "allow_once", "optionId": "ok"}, {"kind": "reject_once", "optionId": "no"}]

            # Unsandboxed adapter (default terminal_sandbox_enforced=False) MUST NOT auto-approve ANY unattended command
            broker_unsandboxed = acp_permissions.AcpPermissionBroker(
                access="project-autonomous",
                role="lead",
                phase="running",
                allow_push=True,
                effective_cwd=str(proj),
                extra_paths=[str(extra)],
                escalation_policy="auto_in_project",
                headless=True,
            )
            for cmd in ("./build.sh", "cargo test", "git status", "git push origin main"):
                res_unsandboxed = broker_unsandboxed.evaluate({
                    "toolCall": {"kind": "execute", "rawInput": {"command": cmd}},
                    "options": opts,
                })
                self.assertEqual(res_unsandboxed["decision"], "deny", msg=cmd)
                self.assertEqual(res_unsandboxed["reason"], "headless_policy_denied", msg=cmd)

            broker = acp_permissions.AcpPermissionBroker(
                access="project-autonomous",
                role="lead",
                phase="running",
                allow_push=False,
                effective_cwd=str(proj),
                extra_paths=[str(extra)],
                escalation_policy="auto_in_project",
                terminal_sandbox_enforced=True,
            )
            # Allowlisted in-project command allowed autonomously only when terminal_sandbox_enforced=True
            res = broker.evaluate({
                "toolCall": {"kind": "execute", "rawInput": {"command": "./build.sh"}},
                "options": opts,
            })
            self.assertEqual(res["decision"], "allow_once")
            self.assertEqual(res["reason"], "autonomous_project_allowed")

            # Arbitrary executables, pip install, URLs, shell wrappers & outside paths must NOT be auto-approved
            broker_headless = acp_permissions.AcpPermissionBroker(
                access="project-autonomous",
                role="lead",
                phase="running",
                allow_push=False,
                effective_cwd=str(proj),
                extra_paths=[str(extra)],
                escalation_policy="auto_in_project",
                terminal_sandbox_enforced=True,
                headless=True,
            )
            for bad_cmd in (
                "sh -c 'cat ~/.ssh/id_rsa'",
                "cat /etc/passwd",
                f"cat {outside}/secret.txt",
                "python3 -m pip install evil-pkg",
                "curl https://example.com/script.sh",
            ):
                res_bad = broker_headless.evaluate({
                    "toolCall": {"kind": "execute", "rawInput": {"command": bad_cmd}},
                    "options": opts,
                })
                self.assertEqual(res_bad["decision"], "deny", msg=bad_cmd)

            # Privilege escalation and git push remain blocked
            res_sudo = broker.evaluate({
                "toolCall": {"kind": "execute", "rawInput": {"command": "sudo rm -rf /tmp/x"}},
                "options": opts,
            })
            self.assertEqual(res_sudo["decision"], "deny")
            self.assertEqual(res_sudo["reason"], "command_forbidden")

            res_push = broker.evaluate({
                "toolCall": {"kind": "execute", "rawInput": {"command": "git push origin main"}},
                "options": opts,
            })
            self.assertEqual(res_push["decision"], "deny")
            self.assertEqual(res_push["reason"], "git_push_disabled")

            # Extra folder edit allowed; outside folder and credentials denied
            res_extra = broker.evaluate({
                "toolCall": {"kind": "edit", "rawInput": {"path": str(extra / "lib.py")}},
                "options": opts,
            })
            self.assertEqual(res_extra["decision"], "allow_once")

            res_cred = broker.evaluate({
                "toolCall": {"kind": "edit", "rawInput": {"path": str(extra / "auth.json")}},
                "options": opts,
            })
            self.assertEqual(res_cred["decision"], "deny")

            res_out = broker.evaluate({
                "toolCall": {"kind": "edit", "rawInput": {"path": str(outside / "x.txt")}},
                "options": opts,
            })
            self.assertEqual(res_out["decision"], "deny")

    def test_skip_and_report_denies_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            opts = [{"kind": "allow_once", "optionId": "ok"}, {"kind": "reject_once", "optionId": "no"}]
            broker = acp_permissions.AcpPermissionBroker(
                access="project-commands",
                role="lead",
                phase="running",
                allow_push=False,
                effective_cwd=tmp,
                escalation_policy="skip_and_report",
            )
            res = broker.evaluate({
                "toolCall": {"kind": "execute", "rawInput": {"command": "curl https://example.com"}},
                "options": opts,
            })
            self.assertEqual(res["decision"], "deny")
            self.assertEqual(res["reason"], "skipped_unattended")


class AcpClientModeAndVersionTest(unittest.TestCase):
    def test_manifest_version_not_hardcoded(self):
        manifest = json.loads((Path(__file__).resolve().parent.parent / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(acp_client._manifest_version(), manifest["version"])

    def test_write_preserves_executable_bit(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "run.sh"
            script.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
            os.chmod(script, 0o755)
            session = acp_client.AcpClientSession(
                process=None,
                effective_cwd=tmp,
                broker=acp_permissions.AcpPermissionBroker(
                    access="project-edit", role="lead", phase="running", allow_push=False, effective_cwd=tmp
                ),
            )
            session._write_confined_text_file("run.sh", "#!/bin/sh\necho new\n")
            self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)
            self.assertIn("echo new", script.read_text(encoding="utf-8"))


class GitPorcelainZTest(unittest.TestCase):
    def test_porcelain_z_handles_arrow_filename_and_renames(self):
        raw = " M a -> b.txt\0R  new name.py\0old name.py\0?? plain.md\0"
        parsed = project_git._parse_porcelain_z(raw)
        self.assertEqual(parsed, [
            {"status": "M", "path": "a -> b.txt"},
            {"status": "R", "path": "new name.py"},
            {"status": "??", "path": "plain.md"},
        ])


class ProjectSetupAdvisorTest(unittest.TestCase):
    def test_hardware_tiers_and_goals(self):
        rec_low = project_access.recommend_project_setup(
            "code_feature",
            hardware={"vram_gb": 4, "ram_gb": 16, "gpu_name": "Intel iGPU"},
            installed_agents=["claude", "codex"],
            local_servers=[],
        )
        self.assertEqual(rec_low["hardware_tier"], "cloud_first")
        self.assertEqual(rec_low["recommended_access"], "project-commands")
        self.assertTrue(rec_low["use_worktree"])
        self.assertEqual(len(rec_low["suggested_team"]), 2)

        rec_long = project_access.recommend_project_setup(
            "long_job",
            hardware={"vram_gb": 24, "ram_gb": 64, "gpu_name": "RTX 4090"},
            installed_agents=["codex", "claude"],
            local_servers=["llamacpp"],
        )
        self.assertEqual(rec_long["hardware_tier"], "local_sweet_spot")
        self.assertEqual(rec_long["recommended_access"], "project-autonomous")
        self.assertEqual(rec_long["escalation_policy"], "auto_in_project")
        self.assertIn("llama.cpp", rec_long["local_llm_strategy"])

        self.assertEqual(project_access.agent_enforcement("codex")["kind"], "os-sandbox")
        self.assertEqual(project_access.agent_enforcement("pi")["kind"], "unfenced-host")

        rec_offline = project_access.recommend_project_setup(
            "private_local",
            hardware={"vram_gb": 24, "ram_gb": 64, "gpu_name": "RTX 4090"},
            installed_agents=["claude", "codex"],
            local_servers=["llamacpp"],
            local_agents=[],
        )
        self.assertEqual(rec_offline["suggested_team"], [])

    def test_long_job_disables_autonomous_without_sandboxed_agent(self):
        # Unconfined CLI agents (claude, copilot) must NOT get unattended project-autonomous
        rec = project_access.recommend_project_setup(
            "long_job",
            hardware={"vram_gb": 16, "ram_gb": 32},
            installed_agents=["claude", "copilot"],
        )
        self.assertEqual(rec["recommended_access"], "project-commands")
        self.assertEqual(rec["escalation_policy"], "skip_and_report")
        self.assertEqual(rec["suggested_team"][0]["agent"], "claude")
        self.assertEqual(rec["suggested_team"][0]["access"], "project-commands")

        # When codex (OS-enforced workspace-write sandbox) is installed, it leads autonomously
        rec_codex = project_access.recommend_project_setup(
            "long_job",
            hardware={"vram_gb": 16, "ram_gb": 32},
            installed_agents=["claude", "codex"],
        )
        self.assertEqual(rec_codex["recommended_access"], "project-autonomous")
        self.assertEqual(rec_codex["suggested_team"][0]["agent"], "codex")
        self.assertEqual(rec_codex["suggested_team"][0]["access"], "project-autonomous")
        self.assertEqual(rec_codex["suggested_team"][1]["agent"], "claude")
        self.assertEqual(rec_codex["suggested_team"][1]["access"], "read-only")

    def test_resolve_transport_blocks_unconfined_autonomous_cli(self):
        import project_center
        unconfined_claude = {
            "id": "claude",
            "run_commands_argv": ["claude", "-p"],
            "cli_sandbox_enforced": False,
            "capabilities": {"project-commands": {"edit": True, "shell": True, "outside_project": True}},
            "acp_project_ready": True,
            "acp_argv": ["claude-agent-acp"],
        }
        # Direct CLI autonomous without sandbox -> refused
        member_cli = {"agent": "claude", "role": "lead", "access": "project-autonomous", "model": "sonnet"}
        with self.assertRaises(project_center.ProjectError) as ctx:
            project_center._resolve_transport(member_cli, "running", {"allow_push": False}, unconfined_claude)
        self.assertEqual(ctx.exception.code, "project_autonomous_requires_sandbox")

        # Even if cli_sandbox_enforced were erroneously True while outside_project is True -> refused
        contradictory = dict(unconfined_claude, cli_sandbox_enforced=True)
        with self.assertRaises(project_center.ProjectError) as ctx2:
            project_center._resolve_transport(member_cli, "running", {"allow_push": False}, contradictory)
        self.assertEqual(ctx2.exception.code, "project_autonomous_requires_sandbox")

        # Sandboxed codex CLI -> allowed
        sandboxed_codex = {
            "id": "codex",
            "run_commands_argv": ["codex", "exec", "--sandbox", "workspace-write"],
            "cli_sandbox_enforced": True,
            "capabilities": {"project-commands": {"edit": True, "shell": True, "outside_project": False}},
        }
        transport, key = project_center._resolve_transport(
            {"agent": "codex", "role": "lead", "access": "project-autonomous"},
            "running",
            {"allow_push": False},
            sandboxed_codex,
        )
        self.assertEqual((transport, key), ("cli", "run_commands_argv"))

    def test_adapter_capabilities_gate_project_autonomous(self):
        import json
        from pathlib import Path
        import adapter_data
        root = Path(__file__).resolve().parent.parent / "adapters"
        codex_caps = project_access.project_capabilities(json.loads(adapter_data.load(root / "codex.toml").project))
        claude_caps = project_access.project_capabilities(json.loads(adapter_data.load(root / "claude.toml").project))
        agy_caps = project_access.project_capabilities(json.loads(adapter_data.load(root / "agy.toml").project))
        self.assertIn("project-autonomous", codex_caps)
        self.assertNotIn("project-autonomous", claude_caps)
        self.assertNotIn("project-autonomous", agy_caps)


if __name__ == "__main__":
    unittest.main()
