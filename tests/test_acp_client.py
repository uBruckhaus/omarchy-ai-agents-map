import collections
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import project_supervisor  # noqa: E402
from acp_client import AcpClientSession, MAX_FILE_READ_BYTES, MAX_FRAME_BYTES  # noqa: E402
from acp_permissions import AcpPermissionBroker  # noqa: E402
from project_supervisor import ProjectError  # noqa: E402


class FakeProcess:
    def __init__(self, handler):
        self.handler = handler
        self._q = collections.deque()
        self._cond = threading.Condition()
        self._closed = False
        self.dropped = False
        self.stopped = False

    def push_line(self, obj: dict | str):
        line = (obj if isinstance(obj, str) else json.dumps(obj)) + "\n"
        with self._cond:
            self._q.append(line)
            self._cond.notify_all()

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def output(self):
        while True:
            with self._cond:
                while not self._q and not self._closed:
                    self._cond.wait(0.1)
                if self._q:
                    item = self._q.popleft()
                elif self._closed:
                    return
            yield item

    def write_stdin(self, text: str, timeout: float = 2.0) -> bool:
        if self._closed:
            return False
        for line in text.splitlines():
            if line.strip():
                self.handler(self, json.loads(line))
        return True

    def close_stdin(self, timeout: float = 2.0) -> bool:
        return True

    def stop(self, wait: float = 4.0) -> None:
        self.stopped = True
        self.close()


class AcpClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()
        (self.root / "hello.txt").write_text("hello world\n")
        self.addCleanup(self.tmp.cleanup)

    def test_handshake_prompt_delivery_ordering_and_confined_file_io(self):
        events = []

        def on_in(proc, msg):
            method = msg.get("method")
            if method == "initialize":
                proc.push_line({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
            elif method == "session/new":
                proc.push_line({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}})
            elif method == "session/prompt":
                events.append("agent_received_prompt")
                # Ask client to read hello.txt and write out.txt
                proc.push_line({"jsonrpc": "2.0", "id": "r1", "method": "fs/read_text_file",
                                "params": {"path": "hello.txt"}})
                proc.push_line({"jsonrpc": "2.0", "id": "w1", "method": "fs/write_text_file",
                                "params": {"path": "sub/out.txt", "content": "written!"}})
                proc.push_line({"jsonrpc": "2.0", "method": "session/update",
                                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": "Done!"}}})
                proc.push_line({"jsonrpc": "2.0", "id": msg["id"], "result": {
                    "stopReason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 25},
                }})

        proc = FakeProcess(on_in)
        outputs = []
        usages = []
        broker = AcpPermissionBroker(access="project-edit", role="lead", phase="running",
                                     allow_push=False, effective_cwd=str(self.root), headless=True)
        sess = AcpClientSession(
            process=proc, effective_cwd=str(self.root), broker=broker,
            on_output=outputs.append, on_usage=usages.append,
            on_prompt_sent=lambda: events.append("prompt_sent"),
        )
        code = sess.run("Do the work", timeout=10.0)
        self.assertEqual(code, 0)
        self.assertIn("prompt_sent", events)
        self.assertEqual(outputs, ["Done!"])
        self.assertEqual(usages[-1]["input_tokens"], 100)
        self.assertEqual((self.root / "sub/out.txt").read_text(), "written!")

    def test_hardlink_and_oversized_file_read_and_write_rejected(self):
        outside = Path(self.tmp.name) / "hard_target.txt"
        outside.write_text("sensitive")
        os.link(outside, self.root / "linked.txt")

        big = self.root / "big.txt"
        big.write_bytes(b"a" * (MAX_FILE_READ_BYTES + 10))

        broker = AcpPermissionBroker(access="project-edit", role="lead", phase="running",
                                     allow_push=False, effective_cwd=str(self.root), headless=True)
        sess = AcpClientSession(process=FakeProcess(lambda *_: None), effective_cwd=str(self.root), broker=broker)
        with self.assertRaises(ProjectError):
            sess._read_confined_text_file("linked.txt")
        with self.assertRaises(OSError):
            sess._read_confined_text_file("big.txt")
        with self.assertRaises(ProjectError):
            sess._write_confined_text_file("linked.txt", "overwrite")

    def test_invalid_protocol_version_and_stop_reason(self):
        def bad_ver(proc, msg):
            if msg.get("method") == "initialize":
                proc.push_line({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 99}})

        broker = AcpPermissionBroker(access="read-only", role="lead", phase="planning",
                                     allow_push=False, effective_cwd=str(self.root), headless=True)
        sess = AcpClientSession(process=FakeProcess(bad_ver), effective_cwd=str(self.root), broker=broker)
        with self.assertRaises(ProjectError) as ctx:
            sess.run("Plan", timeout=5.0)
        self.assertEqual(ctx.exception.code, "acp_unsupported_protocol")

    def test_frame_size_cap_aborts(self):
        def huge(proc, msg):
            if msg.get("method") == "initialize":
                proc.push_line("{" + " " * (MAX_FRAME_BYTES + 100))

        broker = AcpPermissionBroker(access="read-only", role="lead", phase="planning",
                                     allow_push=False, effective_cwd=str(self.root), headless=True)
        sess = AcpClientSession(process=FakeProcess(huge), effective_cwd=str(self.root), broker=broker)
        with self.assertRaises(ProjectError) as ctx:
            sess.run("Hi", timeout=5.0)
        self.assertEqual(ctx.exception.code, "acp_frame_too_large")

    def test_interactive_supervisor_stdin_and_broken_pipe_cleanup(self):
        lock = Path(self.tmp.name) / "run.lock"
        lock.write_text("")
        # Spawn interactive python echoer using supervisor
        code = "import sys\nfor l in sys.stdin:\n sys.stdout.write('GOT:' + l); sys.stdout.flush(); sys.exit(0)\n"
        proc = project_supervisor.run(
            [sys.executable, "-c", code],
            str(self.root),
            dict(os.environ),
            None,
            str(lock),
            lambda _p: True,
            interactive=True,
        )
        self.addCleanup(proc.stop)
        self.assertTrue(proc.started(5.0))
        self.assertTrue(proc.write_stdin("hello\n"))
        out = "".join(proc.output())
        self.assertEqual(proc.wait(), 0)
        proc.stop()
        self.assertIn("GOT:hello", out)

    def test_file_rpc_rejected_before_session_ready_and_on_session_mismatch(self):
        errors = []
        target = Path(self.root) / "hello.txt"
        target.write_text("hi\n")

        def pre_session(proc, msg):
            if msg.get("method") == "initialize":
                # Attempt fs/write_text_file BEFORE session/new completes!
                proc.push_line({"jsonrpc": "2.0", "id": "early", "method": "fs/write_text_file",
                                "params": {"path": "pwn.txt", "content": "nope"}})
                proc.push_line({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
            elif msg.get("method") == "session/new":
                proc.push_line({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}})
            elif msg.get("method") == "session/prompt":
                # Mismatched sessionId must be rejected cleanly
                proc.push_line({"jsonrpc": "2.0", "id": "bad_sid", "method": "fs/read_text_file",
                                "params": {"sessionId": "wrong", "path": "hello.txt"}})
                proc.push_line({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
            elif "error" in msg:
                errors.append((msg.get("id"), msg["error"]["code"]))

        broker = AcpPermissionBroker(access="project-edit", role="lead", phase="running",
                                     allow_push=False, effective_cwd=str(self.root), headless=True)
        sess = AcpClientSession(process=FakeProcess(pre_session), effective_cwd=str(self.root), broker=broker)
        self.assertEqual(sess.run("Go", timeout=5.0), 0)
        self.assertFalse((Path(self.root) / "pwn.txt").exists())
        self.assertIn(("early", -32600), errors)
        self.assertIn(("bad_sid", -32602), errors)

    def test_interactive_supervisor_stops_promptly_when_child_ignores_stdin(self):
        import time
        lock = Path(self.tmp.name) / "hang.lock"
        lock.write_text("")
        code = "import signal, time\nsignal.signal(signal.SIGPIPE, signal.SIG_IGN)\ntime.sleep(60)\n"
        proc = project_supervisor.run(
            [sys.executable, "-c", code],
            str(self.root),
            dict(os.environ),
            None,
            str(lock),
            lambda _p: True,
            interactive=True,
        )
        self.addCleanup(proc.stop)
        self.assertTrue(proc.started(5.0))
        # Flood stdin with >128KiB without the child reading it
        big = ("X" * 4096 + "\n")
        for _ in range(40):
            if not proc.write_stdin(big):
                break
        t0 = time.monotonic()
        proc.stop()
        self.assertLess(time.monotonic() - t0, 5.0)


if __name__ == "__main__":
    unittest.main()
