import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import models_ctl as mc  # noqa: E402

TREE = [
    {"type": "file", "path": "Model-Q4_K_M.gguf", "lfs": {"size": 5_000_000_000}},
    {"type": "file", "path": "Model-Q8_0.gguf", "lfs": {"size": 9_000_000_000}},
    {"type": "file", "path": "Model.mmproj-Q8_0.gguf", "lfs": {"size": 700_000_000}},
    {"type": "file", "path": "BF16/Model-BF16-00001-of-00002.gguf", "lfs": {"size": 9_000_000_000}},
    {"type": "file", "path": "BF16/Model-BF16-00002-of-00002.gguf", "lfs": {"size": 8_000_000_000}},
    {"type": "file", "path": "../evil.gguf", "size": 1},
    {"type": "file", "path": "README.md", "size": 10},
]


class ModelsTest(unittest.TestCase):
    def test_files_group_split_skip_mmproj_and_recommend(self):
        with mock.patch.object(mc, "_json_list", lambda url: TREE):
            entries = mc.files("someone/Model-GGUF", vram=12 * 2**30)
        names = [(e.name, e.quant, e.size) for e in entries]
        self.assertEqual(names, [("Model-Q4_K_M", "Q4_K_M", 5_000_000_000), ("Model-Q8_0", "Q8_0", 9_000_000_000),
                                 ("Model-BF16", "BF16", 17_000_000_000)])
        self.assertEqual([e.recommended for e in entries], [True, False, False])
        self.assertEqual(entries[2].paths, ["BF16/Model-BF16-00001-of-00002.gguf", "BF16/Model-BF16-00002-of-00002.gguf"])
        self.assertFalse(entries[2].fits)

    def test_bad_names_refused(self):
        with self.assertRaises(ValueError):
            mc.files("../etc", 0)
        with self.assertRaises(ValueError):
            mc.ollama_pull("bad name;rm", "127.0.0.1:11434", lambda *a: None, lambda: False)

    def test_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            originals, router = root / "Models", root / "Models/router"
            router.mkdir(parents=True)
            (originals / "a.gguf").write_text("x")
            (router / "a.gguf").symlink_to(originals / "a.gguf")
            self.assertEqual(mc.gguf_target("llamacpp", router, "u/r"), (originals, router))
            self.assertEqual(mc.gguf_target("lmstudio", originals, "u/r"), (originals / "u/r", None))
            self.assertEqual(mc.gguf_target("llamacpp", originals, "u/r"), (originals, None))
            # Links into several folders (Uwe's router, 2026-10-20): never a real file among the links,
            # where llama-models-sync deleted it; into the common folder in LM Studio's layout.
            (originals / "pub/b").mkdir(parents=True)
            (originals / "pub/b/b.gguf").write_text("x")
            (router / "b.gguf").symlink_to(originals / "pub/b/b.gguf")
            self.assertEqual(mc.gguf_target("llamacpp", router, "u/r"), (originals / "u/r", router))

    def test_listener_owner_from_proc(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "tcp").write_text(
                "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                "   0: 0100007F:2CAA 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 1\n")
            self.assertEqual(mc.loopback_listeners(11434, tmp), [1000])
            self.assertEqual(mc.loopback_listeners(8080, tmp), [])

    def test_ollama_name(self):
        self.assertEqual(mc.ollama_name_for("u/Model-GGUF", mc.GgufFile("Model-Q4_K_M", [], 1, "Q4_K_M")),
                         "hf.co/u/Model-GGUF:Q4_K_M")


class OllamaCreateTest(unittest.TestCase):
    def test_path_that_could_break_the_modelfile_is_refused_before_anything_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('a"b.gguf', "a\\b.gguf", "a\nFROM x.gguf", "a\rb.gguf"):
                path = Path(tmp) / name
                path.write_bytes(b"GGUF")
                with mock.patch.object(mc, "require_own_listener") as listener, \
                        mock.patch("ai_core.read_bounded_output") as run:
                    with self.assertRaises(ValueError):
                        mc.ollama_create(path, "127.0.0.1:11434")
                listener.assert_not_called()
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class ContextTest(unittest.TestCase):
    def test_ini_text(self):
        import context_ctl as cc
        ini = "version = 1\n\n[*]\nctx-size = 8192\n\n; comment\n[A]\ncache-type-k = q4_0\nctx-size = 4096\n\n[B]\nx = 1\n"
        new = cc.llama_context_text(ini, "A", 98304)
        self.assertIn("[A]\ncache-type-k = q4_0\nctx-size = 98304\n", new)
        self.assertIn("[*]\nctx-size = 8192", new)
        self.assertIn("; comment", new)
        self.assertIn("[B]\nctx-size = 65536\nx = 1", cc.llama_context_text(ini, "B", 65536))
        self.assertTrue(cc.llama_context_text(ini, "C", 4096).endswith("[C]\nctx-size = 4096\n"))
        with self.assertRaises(ValueError):
            cc.llama_context_text(ini, "bad]name", 4096)

    def test_kv_bytes(self):
        import context_ctl as cc
        meta = {"general.architecture": "x", "x.block_count": 10, "x.attention.head_count": 8,
                "x.attention.head_count_kv": 2, "x.embedding_length": 1024}
        # 10 layers × 2 heads × (128 + 128) × 2 bytes (f16)
        self.assertEqual(cc.kv_bytes_per_token(meta, "f16"), 10 * 2 * 256 * 2)
        meta["x.attention.head_count_kv"] = [2, 0, 2, 0, 2, 0, 2, 0, 2, 0]   # hybrid: half the layers attend
        self.assertEqual(cc.kv_bytes_per_token(meta, "f16"), 5 * 2 * 256 * 2)


class SlidingWindowTest(unittest.TestCase):
    def test_gemma_style(self):
        import context_ctl as cc
        meta = {"general.architecture": "g", "g.block_count": 6, "g.attention.head_count": 16,
                "g.attention.head_count_kv": [8, 8, 8, 8, 8, 1], "g.attention.key_length": 512,
                "g.attention.value_length": 512, "g.attention.key_length_swa": 256, "g.attention.value_length_swa": 256,
                "g.attention.sliding_window": 1024, "g.attention.sliding_window_pattern": [True] * 5 + [False]}
        per_token, fixed = cc.kv_layout(meta, "f16")
        self.assertEqual(per_token, 1 * 1024 * 2)                      # only the global layer grows
        self.assertEqual(fixed, 5 * 8 * 512 * 2 * (1024 + cc.UBATCH))   # the window layers are fixed

    def test_unknown_model(self):
        import context_ctl as cc
        self.assertEqual(cc.kv_layout({"general.architecture": "tts"}), (0, 0))


class LmStudioContextTest(unittest.TestCase):
    def test_defaults_file_and_text(self):
        import json
        import context_ctl as c
        from pathlib import Path
        base = Path("/d")
        ok = {"indexedModelIdentifier": "pub/repo/m-Q4_0.gguf"}
        self.assertEqual(c.lmstudio_defaults_file(ok, base), Path("/d/pub/repo/m-Q4_0.gguf.json"))
        for bad in ("../x/m.gguf", "/etc/passwd", "pub/../../x", "a/b c", "a\nb", "", None, 5):
            self.assertIsNone(c.lmstudio_defaults_file({"indexedModelIdentifier": bad}, base), bad)
        text = c.lmstudio_context_text(json.dumps({"preset": "p", "load": {"fields": [
            {"key": "llm.load.contextLength", "value": 4096}, {"key": "llm.load.gpuOffload", "value": 1}]}}), 65536)
        data = json.loads(text)
        self.assertEqual(data["preset"], "p")
        self.assertEqual(data["load"]["fields"], [{"key": "llm.load.gpuOffload", "value": 1},
                                                  {"key": "llm.load.contextLength", "value": 65536}])
        with self.assertRaises(ValueError):
            c.lmstudio_context_text("{not json", 4096)

    def test_settings_and_model_file(self):
        import json
        import tempfile
        import context_ctl as c
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            entry = {"indexedModelIdentifier": "pub/repo/m.gguf",
                     "entryPoint": {"absPath": f"{root}/models/pub/repo/m.gguf", "rootAbsolutePath": f"{root}/models"}}
            defaults = Path(root, "defaults")
            self.assertEqual(c.lmstudio_settings(entry, defaults), (0, "f16"))
            file = defaults / "pub/repo/m.gguf.json"
            file.parent.mkdir(parents=True)
            file.write_text(c.lmstudio_context_text("", 32768))
            self.assertEqual(c.lmstudio_settings(entry, defaults), (32768, "f16"))
            self.assertIsNone(c.lmstudio_model_file(entry))                 # no such file
            Path(root, "models/pub/repo").mkdir(parents=True)
            Path(root, "models/pub/repo/m.gguf").write_bytes(b"GGUF")
            self.assertEqual(c.lmstudio_model_file(entry), Path(root, "models/pub/repo/m.gguf").resolve())
            outside = dict(entry, entryPoint={"absPath": "/etc/hostname.gguf", "rootAbsolutePath": f"{root}/models"})
            self.assertIsNone(c.lmstudio_model_file(outside))


class LmStudioAutoContextTest(unittest.TestCase):
    def setUp(self):
        import json
        import tempfile
        from pathlib import Path
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        (self.root / ".internal").mkdir()
        (self.root / "models/pub/repo").mkdir(parents=True)
        self.model = self.root / "models/pub/repo/m.gguf"
        self.model.write_bytes(b"GGUF")
        (self.root / ".internal/model-index-cache.json").write_text(json.dumps({"models": [{
            "defaultIdentifier": "m", "domain": "llm", "indexedModelIdentifier": "pub/repo/m.gguf",
            "entryPoint": {"absPath": str(self.model), "rootAbsolutePath": str(self.root / "models")}}]}))
        self.defaults = self.root / "defaults"

    def tearDown(self):
        self.dir.cleanup()

    def test_sets_best_when_nothing_set(self):
        import context_ctl as c
        old_fit = c.fit
        c.fit = lambda *_a, **_k: c.Fit(native=131072, best=65536, per_token=1, model_size=1)
        try:
            ctx, path, old, new = c.lmstudio_auto_context("m", 24 * 2**30, self.root, self.defaults)
        finally:
            c.fit = old_fit
        self.assertEqual(ctx, 65536)
        self.assertEqual(path, self.defaults / "pub/repo/m.gguf.json")
        self.assertEqual(old, "")
        self.assertIn('"value": 65536', new)

    def test_keeps_users_context(self):
        import context_ctl as c
        path = self.defaults / "pub/repo/m.gguf.json"
        path.parent.mkdir(parents=True)
        path.write_text(c.lmstudio_context_text("", 16384))
        ctx, got, old, new = c.lmstudio_auto_context("m", 24 * 2**30, self.root, self.defaults)
        self.assertEqual((ctx, got), (16384, path))
        self.assertEqual(old, new)                       # nothing to change

    def test_unknown_model_or_no_gpu(self):
        import context_ctl as c
        self.assertEqual(c.lmstudio_auto_context("other", 24 * 2**30, self.root, self.defaults), (0, None, "", ""))
        self.assertEqual(c.lmstudio_auto_context("m", 0, self.root, self.defaults), (0, None, "", ""))


class DownloadFolderTest(unittest.TestCase):
    def test_download_gguf_into_chosen_folder_creates_missing_dirs_and_links(self):
        from pathlib import Path
        import install_ctl
        import models_ctl
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chosen = root / "custom/sub"
            router = root / "llama.cpp-router"          # does not exist yet
            entry = models_ctl.GgufFile("demo.gguf", ["demo.gguf"], 4)
            old_dl = install_ctl.download
            old_pin = models_ctl.pinned_parts

            def fake_download(_url, target, _size, *_rest, **_kw):
                target.write_bytes(b"GGUF")
            install_ctl.download = fake_download
            models_ctl.pinned_parts = lambda repo, e, base: ("a" * 40, [("demo.gguf", 4, DEMO_SHA)])
            try:
                out = models_ctl.download_gguf("llamacpp", router, "owner/repo", entry, lambda *_: None,
                                               lambda: False, into=chosen)
                self.assertEqual(out, chosen / "demo.gguf")
                self.assertTrue(out.is_file())
                self.assertTrue((router / "demo.gguf").is_symlink())
                self.assertEqual((router / "demo.gguf").resolve(), out.resolve())

                # Also works when runtime has no models_dir yet (e.g. LM Studio).
                chosen2 = root / "lm-custom"
                out2 = models_ctl.download_gguf("lmstudio", None, "owner/repo", entry, lambda *_: None,
                                                lambda: False, into=chosen2)
                self.assertEqual(out2, chosen2 / "demo.gguf")
                self.assertTrue(out2.is_file())

                # Replaces an own dangling symlink in link_dir instead of raising FileExistsError.
                dangling_router = root / "router-dangling"
                dangling_router.mkdir()
                (dangling_router / "demo.gguf").symlink_to(root / "deleted/demo.gguf")
                chosen3 = root / "custom3"
                out3 = models_ctl.download_gguf("llamacpp", dangling_router, "owner/repo", entry, lambda *_: None,
                                                lambda: False, into=chosen3)
                self.assertEqual((dangling_router / "demo.gguf").resolve(), out3.resolve())

                # Rejects symlink leaf directory, '..' traversal, and group/world-writable target.
                real_dir = root / "real"
                real_dir.mkdir()
                link_leaf = root / "link-leaf"
                link_leaf.symlink_to(real_dir)
                with self.assertRaises(RuntimeError):
                    models_ctl.download_gguf("llamacpp", None, "owner/repo", entry, lambda *_: None,
                                             lambda: False, into=link_leaf)
                with self.assertRaises(RuntimeError):
                    models_ctl.download_gguf("llamacpp", None, "owner/repo", entry, lambda *_: None,
                                             lambda: False, into=root / "a/../b")
                shared = root / "world-writable"
                shared.mkdir()
                shared.chmod(0o777)
                with self.assertRaises(RuntimeError):
                    models_ctl.download_gguf("llamacpp", None, "owner/repo", entry, lambda *_: None,
                                             lambda: False, into=shared)
            finally:
                install_ctl.download = old_dl
                models_ctl.pinned_parts = old_pin


DEMO_SHA = __import__("hashlib").sha256(b"GGUF").hexdigest()
REV = "0123456789abcdef0123456789abcdef01234567"


class PinnedDownloadTest(unittest.TestCase):
    """HANCORE 2.4.5: downloads bound to the exact repo revision and SHA-256; never a same-named
    file of another model kept, resumed or replaced."""

    def setUp(self):
        import hashlib
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.folder = self.root / "models"
        self.folder.mkdir()
        self.good = b"GGUF-the-right-model"
        self.sha = hashlib.sha256(self.good).hexdigest()
        self.entry = mc.GgufFile("m", ["sub/m.gguf"], len(self.good))
        self.urls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fetch_json(self, url, **_kw):
        self.assertEqual(url, "https://hf.example/api/models/owner/repo")
        return {"sha": REV}

    def tree(self, url):
        self.assertEqual(url, f"https://hf.example/api/models/owner/repo/tree/{REV}?recursive=1")
        return [{"type": "file", "path": "sub/m.gguf", "lfs": {"oid": self.sha, "size": len(self.good)}}]

    def run_download(self, body=None):
        import install_ctl
        import netfetch
        body = self.good if body is None else body

        def fake_curl(argv, stdout, **_kw):
            self.urls.append(argv[-1])
            os.write(stdout, body)
            return mock.Mock(poll=lambda: 0, returncode=0, wait=lambda: 0,
                             stderr=mock.Mock(read=lambda n: b"", close=lambda: None))
        with mock.patch.object(netfetch, "fetch_json", self.fetch_json), \
                mock.patch.object(mc, "_json_list", self.tree), \
                mock.patch.object(install_ctl.subprocess, "Popen", fake_curl):
            return mc.download_gguf("lmstudio", None, "owner/repo", self.entry, lambda *a: None, lambda: False,
                                    base="https://hf.example", into=self.folder)

    def test_downloads_the_pinned_revision_and_checks_the_digest(self):
        out = self.run_download()
        self.assertEqual(out.read_bytes(), self.good)
        self.assertEqual(self.urls, [f"https://hf.example/owner/repo/resolve/{REV}/sub/m.gguf"])
        self.assertEqual([p.name for p in self.folder.iterdir()], ["m.gguf"])

    def test_wrong_bytes_are_not_kept(self):
        with self.assertRaises(RuntimeError):
            self.run_download(body=b"GGUF-another-model!!")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_same_named_file_of_same_size_from_another_model_is_refused_and_left(self):
        other = self.folder / "m.gguf"
        other.write_bytes(b"GGUF-another-model!!")              # same size, other bytes
        self.assertEqual(len(other.read_bytes()), len(self.good))
        import install_ctl
        with self.assertRaises(install_ctl.TargetExists):
            self.run_download()
        self.assertEqual(other.read_bytes(), b"GGUF-another-model!!")
        self.assertEqual(self.urls, [])                       # nothing downloaded

    def test_same_named_file_of_other_size_is_never_replaced(self):
        other = self.folder / "m.gguf"
        other.write_bytes(b"a much larger different model file")
        import install_ctl
        with self.assertRaises(install_ctl.TargetExists):
            self.run_download()
        self.assertEqual(other.read_bytes(), b"a much larger different model file")

    def test_the_same_file_is_kept_without_downloading(self):
        (self.folder / "m.gguf").write_bytes(self.good)
        out = self.run_download()
        self.assertEqual(out.read_bytes(), self.good)
        self.assertEqual(self.urls, [])

    def test_a_partial_of_another_model_is_not_resumed(self):
        import install_ctl
        stale = self.folder / "m.gguf.part"                   # the old, name-only staging file
        stale.write_bytes(b"GGUF-ano")
        out = self.run_download()
        self.assertEqual(out.read_bytes(), self.good)
        self.assertEqual(stale.read_bytes(), b"GGUF-ano")     # not used
        staging = install_ctl.staging_path(out, self.sha)
        self.assertEqual(staging.name, f"m.gguf.{self.sha[:16]}.part")
        self.assertFalse(staging.exists())

    def test_no_checksum_or_revision_stops_before_downloading(self):
        self.tree = lambda url: [{"type": "file", "path": "sub/m.gguf", "size": len(self.good)}]
        with self.assertRaises(RuntimeError):
            self.run_download()
        self.fetch_json = lambda url, **kw: {"sha": "main"}
        with self.assertRaises(RuntimeError):
            self.run_download()
        self.assertEqual(self.urls, [])

    def test_place_new_without_hard_links_is_atomic_and_never_replaces(self):
        import errno
        import install_ctl
        target = self.folder / "y.gguf"
        partial = self.folder / "y.gguf.part"
        no_links = mock.patch.object(install_ctl.os, "link", side_effect=PermissionError(errno.EPERM, "no links"))
        partial.write_bytes(b"new")
        target.write_bytes(b"old")
        with no_links, self.assertRaises(install_ctl.TargetExists):        # renameat2 refuses: EEXIST
            install_ctl._place_new(partial, target, os.lstat(partial))
        self.assertEqual(target.read_bytes(), b"old")
        partial.write_bytes(b"new")
        target.unlink()
        with no_links:
            install_ctl._place_new(partial, target, os.lstat(partial))
        self.assertEqual(target.read_bytes(), b"new")
        self.assertFalse(partial.exists())
        # Neither hard links nor RENAME_NOREPLACE: it stops, the file at target stays.
        partial.write_bytes(b"newer")
        with no_links, mock.patch.object(install_ctl, "_rename_noreplace", return_value=errno.EINVAL), \
                mock.patch.object(install_ctl.os, "replace", side_effect=AssertionError("replaced")), \
                mock.patch.object(install_ctl.os, "rename", side_effect=AssertionError("renamed")):
            with self.assertRaises(RuntimeError):
                install_ctl._place_new(partial, target, os.lstat(partial))
        self.assertEqual(target.read_bytes(), b"new")

    def test_a_complete_staging_file_is_checked_not_asked_for_again(self):
        import install_ctl
        target = self.folder / "m.gguf"
        install_ctl.staging_path(target, self.sha).write_bytes(self.good)
        with mock.patch.object(install_ctl.subprocess, "Popen", side_effect=AssertionError("curl ran")):
            install_ctl.download("https://hf.example/x", target, len(self.good), lambda *a: None, lambda: False,
                                 sha256=self.sha, replace=False)
        self.assertEqual(target.read_bytes(), self.good)
        self.assertEqual([p.name for p in self.folder.iterdir()], ["m.gguf"])

    def test_place_new_never_replaces_a_file_that_appeared(self):
        import install_ctl
        target = self.folder / "x.gguf"
        partial = self.folder / "x.gguf.part"
        partial.write_bytes(b"new")
        target.write_bytes(b"old")
        with self.assertRaises(install_ctl.TargetExists):
            install_ctl._place_new(partial, target, os.lstat(partial))
        self.assertEqual(target.read_bytes(), b"old")
        self.assertFalse(partial.exists())
        partial.write_bytes(b"new")
        target.unlink()
        install_ctl._place_new(partial, target, os.lstat(partial))
        self.assertEqual(target.read_bytes(), b"new")
        self.assertFalse(partial.exists())

