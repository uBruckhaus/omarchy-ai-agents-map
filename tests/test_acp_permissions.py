import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from acp_permissions import AcpPermissionBroker, resolve_confined_path  # noqa: E402
from project_supervisor import ProjectError  # noqa: E402


OPTIONS = [
    {"optionId": "once", "kind": "allow_once"},
    {"optionId": "always", "kind": "allow_always"},
    {"optionId": "reject", "kind": "reject_once"},
]


class AcpPermissionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()
        (self.root / "src").mkdir()
        (self.root / "src/main.py").write_text("print(1)\n")
        self.outside = Path(self.tmp.name) / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("secret\n")
        self.addCleanup(self.tmp.cleanup)

    def test_path_confinement_rejects_escapes_symlinks_creds_and_git_writes(self):
        self.assertEqual(resolve_confined_path(str(self.root), "src/main.py"), (self.root / "src/main.py").resolve())
        with self.assertRaises(ProjectError):
            resolve_confined_path(str(self.root), "../outside/secret.txt")
        with self.assertRaises(ProjectError):
            resolve_confined_path(str(self.root), str(self.outside / "secret.txt"))
        with self.assertRaises(ProjectError):
            resolve_confined_path(str(self.root), "auth.json")
        with self.assertRaises(ProjectError):
            resolve_confined_path(str(self.root), ".git/config", write=True)
        link = self.root / "src/escape_link"
        link.symlink_to(self.outside)
        with self.assertRaises(ProjectError):
            resolve_confined_path(str(self.root), "src/escape_link/secret.txt")
        with self.assertRaises(ProjectError):
            resolve_confined_path(str(self.root), "src/escape_link/newfile.txt", write=True)

    def test_read_only_and_project_edit_policies(self):
        ro = AcpPermissionBroker(access="read-only", role="lead", phase="running", allow_push=False,
                                 effective_cwd=str(self.root), headless=True)
        r = ro.evaluate({"toolCall": {"kind": "read", "locations": [{"path": "src/main.py"}]}, "options": OPTIONS})
        self.assertEqual(r["decision"], "allow_once")
        self.assertEqual(r["response"]["outcome"]["optionId"], "once")

        w = ro.evaluate({"toolCall": {"kind": "edit", "locations": [{"path": "src/main.py"}]}, "options": OPTIONS})
        self.assertEqual(w["decision"], "deny")
        self.assertEqual(w["response"]["outcome"]["optionId"], "reject")

        ed = AcpPermissionBroker(access="project-edit", role="implementer", phase="running", allow_push=False,
                                 effective_cwd=str(self.root), headless=True)
        w2 = ed.evaluate({"toolCall": {"kind": "edit", "locations": [{"path": "src/main.py"}]}, "options": OPTIONS})
        self.assertEqual(w2["decision"], "allow_once")
        ex = ed.evaluate({"toolCall": {"kind": "execute", "rawInput": {"command": "pytest"}}, "options": OPTIONS})
        self.assertEqual(ex["decision"], "deny")

    def test_privilege_escalators_and_git_push_gating(self):
        cmd_no_push = AcpPermissionBroker(access="project-commands", role="lead", phase="running",
                                          allow_push=False, effective_cwd=str(self.root), headless=True)
        self.assertEqual(cmd_no_push.evaluate(
            {"toolCall": {"kind": "execute", "rawInput": {"command": "sudo ls"}}, "options": OPTIONS}
        )["decision"], "deny")
        self.assertEqual(cmd_no_push.evaluate(
            {"toolCall": {"kind": "execute", "rawInput": {"command": "git push origin main"}}, "options": OPTIONS}
        )["decision"], "deny")
        self.assertEqual(cmd_no_push.evaluate(
            {"toolCall": {"kind": "execute", "rawInput": {"command": "pytest -q"}}, "options": OPTIONS}
        )["decision"], "allow_once")

        cmd_push = AcpPermissionBroker(access="project-commands", role="lead", phase="running",
                                       allow_push=True, effective_cwd=str(self.root), headless=True)
        self.assertEqual(cmd_push.evaluate(
            {"toolCall": {"kind": "execute", "rawInput": {"command": "git push origin main"}}, "options": OPTIONS}
        )["decision"], "allow_once")

    def test_allow_for_run_never_maps_allow_always_and_is_argument_scoped(self):
        seen = []
        broker = AcpPermissionBroker(access="project-commands", role="lead", phase="running",
                                     allow_push=False, effective_cwd=str(self.root), headless=False,
                                     on_permission_change=lambda req: seen.append(req))
        result = {}

        def ask_curl():
            result["r1"] = broker.evaluate({
                "toolCall": {"kind": "execute", "title": "curl", "rawInput": {"command": "curl https://example.com"}},
                "options": OPTIONS,
            })

        t = threading.Thread(target=ask_curl)
        t.start()
        for _ in range(100):
            if broker.pending is not None:
                break
            threading.Event().wait(0.01)
        self.assertIsNotNone(broker.pending)
        rid = broker.pending["id"]
        self.assertTrue(broker.reply(rid, "allow_for_run"))
        t.join(timeout=5)
        self.assertEqual(result["r1"]["decision"], "allow_for_run")
        # CRITICAL: wire outcome MUST use allow_once, NEVER allow_always!
        self.assertEqual(result["r1"]["response"]["outcome"]["optionId"], "once")

        # Same exact command replays from cache
        r2 = broker.evaluate({
            "toolCall": {"kind": "execute", "title": "curl", "rawInput": {"command": "curl https://example.com"}},
            "options": OPTIONS,
        })
        self.assertEqual(r2["decision"], "allow_for_run")
        self.assertEqual(r2["response"]["outcome"]["optionId"], "once")

        # Different argument MUST NOT reuse allow_for_run (headless / cancelled now denies)
        broker.headless = True
        r3 = broker.evaluate({
            "toolCall": {"kind": "execute", "title": "curl", "rawInput": {"command": "curl https://evil.test"}},
            "options": OPTIONS,
        })
        self.assertEqual(r3["decision"], "deny")

    def test_concurrent_permission_request_is_denied_without_overwriting_active(self):
        broker = AcpPermissionBroker(access="project-commands", role="lead", phase="running",
                                     allow_push=False, effective_cwd=str(self.root), headless=False)
        res = {}
        t = threading.Thread(target=lambda: res.setdefault("first", broker.evaluate({
            "toolCall": {"kind": "execute", "title": "curl", "rawInput": {"command": "curl https://one.test"}},
            "options": OPTIONS,
        })))
        t.start()
        for _ in range(100):
            if broker.pending is not None:
                break
            threading.Event().wait(0.01)
        rid = broker.pending["id"]
        second = broker.evaluate({
            "toolCall": {"kind": "execute", "title": "curl", "rawInput": {"command": "curl https://two.test"}},
            "options": OPTIONS,
        })
        self.assertEqual(second["decision"], "deny")
        self.assertEqual(second["reason"], "permission_busy")
        self.assertIsNotNone(broker.pending)
        self.assertEqual(broker.pending["id"], rid)
        self.assertTrue(broker.reply(rid, "allow_once"))
        t.join(timeout=5)
        self.assertEqual(res["first"]["decision"], "allow_once")


if __name__ == "__main__":
    unittest.main()
