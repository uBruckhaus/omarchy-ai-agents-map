import io
import os
import re
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ai_core  # noqa: E402
import install_ctl as ic  # noqa: E402
import netfetch  # noqa: E402


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        for name, value in (("HOME", self.home), ("BIN_DIR", self.home / ".local/bin"),
                            ("UNIT_DIR", self.home / ".config/systemd/user")):
            patcher = mock.patch.object(ic, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls = []
        patcher = mock.patch.object(ic, "_systemctl", lambda *a: (self.calls.append(a), (True, ""))[1])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ai_core, "settings_file", return_value=self.home / "settings.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ollama = ic.Ollama()
        self.ollama.env_file = self.home / ".config/ollama/server.env"

    def fake_release(self):
        """A local tar.zst... as .tgz with bin/ollama, served by a fake download."""
        src = self.home / "src"
        (src / "bin").mkdir(parents=True, exist_ok=True)
        (src / "bin/ollama").write_text("#!/bin/sh\n")
        archive = self.home / "ollama-linux-amd64.tgz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(src / "bin", arcname="bin")
        return ic.Release("v9.9.9", [("ollama-linux-amd64.tgz", "https://example.invalid/x", archive.stat().st_size)],
                          {"ollama-linux-amd64.tgz": ic.sha256_of(archive)}), archive

    def install(self, folder, models):
        release, archive = self.fake_release()

        def fake_download(url, target, size, progress, cancelled, done_before=0, total=0, sha256=""):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read_bytes())

        with mock.patch.object(ic, "download", fake_download):
            self.ollama.install(folder, models, True, False, ic.Gpu("amd", index=0, count=2), release,
                                lambda *a: None, lambda: False)

    def test_reviewed_repair_keeps_previous_binary_and_preferences(self):
        folder, models = self.home / "ai/ollama", self.home / "ai/Models"
        self.install(folder, models)
        version = self.ollama.current_version()
        (folder / version / "bin/ollama").write_text("previous")
        self.ollama.env_file.write_text(self.ollama.env_file.read_text() + "USER_CHOICE=keep\n")
        before = self.ollama.env_file.read_bytes()
        target = self.ollama.maintenance_target()
        release, archive = self.fake_release()
        def download(url, destination, *args, **kwargs):
            destination.parent.mkdir(exist_ok=True)
            destination.write_bytes(archive.read_bytes())
        with mock.patch.object(ic, "download", download):
            self.ollama.update(release, ic.Gpu("amd"), lambda *a: None, lambda: False, reviewed=target)
        self.assertEqual(self.ollama.env_file.read_bytes(), before)
        self.assertEqual(next(folder.glob(".previous-*/bin/ollama")).read_text(), "previous")
        with self.assertRaises(RuntimeError):
            self.ollama.update(release, ic.Gpu("amd"), lambda *a: None, lambda: False, reviewed=target)
        (folder / ic.MARKER).write_text('{"runtime":"unrelated"}')
        with self.assertRaises(ValueError):
            self.ollama.maintenance_target()

    def repair(self):
        release, archive = self.fake_release()

        def download(url, destination, *args, **kwargs):
            destination.parent.mkdir(exist_ok=True)
            destination.write_bytes(archive.read_bytes())

        with mock.patch.object(ic, "download", download):
            self.ollama.update(release, ic.Gpu("amd"), lambda *a: None, lambda: False,
                               reviewed=self.ollama.maintenance_target())

    def test_repairs_keep_one_tracked_backup_and_leave_unrelated_folders(self):
        folder = self.home / "ollama"
        self.install(folder, self.home / "models")
        other = folder / (".previous-" + "a" * 24)
        other.mkdir()
        (other / "notes").write_text("mine")
        for n in range(3):
            (folder / "current/bin/ollama").write_text(f"version {n}")
            self.repair()
            backups = list(folder.glob(".previous-*/bin/ollama"))
            self.assertEqual([x.read_text() for x in backups], [f"version {n}"])
        self.assertEqual((other / "notes").read_text(), "mine")

    def test_changed_backup_and_redirected_backup_are_kept(self):
        folder = self.home / "ollama"
        self.install(folder, self.home / "models")
        self.repair()
        first = next(folder.glob(".previous-*"))
        (first / "bin/ollama").write_text("modified")
        self.repair()
        self.assertEqual((first / "bin/ollama").read_text(), "modified")
        second = folder / self.ollama.marker(folder)["repair_backup"]["name"]
        outside = self.home / "outside"
        second.rename(outside)
        second.symlink_to(outside, target_is_directory=True)
        self.repair()
        self.assertTrue(second.is_symlink())
        self.assertTrue((outside / "bin/ollama").is_file())

    def test_restart_failure_keeps_the_last_known_backup(self):
        folder = self.home / "ollama"
        self.install(folder, self.home / "models")
        self.repair()
        backup = self.ollama.marker(folder)["repair_backup"]
        with mock.patch.object(ic, "_systemctl", side_effect=lambda op, *args: (op != "restart", "failed")):
            with self.assertRaisesRegex(RuntimeError, "did not start"):
                self.repair()
        self.assertEqual(self.ollama.marker(folder)["repair_backup"], backup)
        self.assertTrue((folder / backup["name"] / "bin/ollama").is_file())
        self.assertEqual(len(list(folder.glob(".previous-*"))), 2)

    def test_backup_cannot_remove_models_or_escape_the_install_folder(self):
        folder = self.home / "ollama"
        self.install(folder, self.home / "models")
        self.repair()
        first = next(folder.glob(".previous-*"))
        with mock.patch.object(self.ollama, "models_folder", return_value=str(first / "bin")):
            self.repair()
        self.assertTrue((first / "bin/ollama").exists())
        mark = self.ollama.marker(folder)
        outside = self.home / "outside"
        outside.mkdir()
        mark["repair_backup"] = {"name": "../outside", "snapshot": ic._repair_snapshot(outside)}
        self.ollama.write_marker(folder, mark)
        self.repair()
        self.assertTrue(outside.is_dir())

    def test_install_layout_env_and_service(self):
        folder, models = self.home / "ai/ollama", self.home / "ai/Models"
        self.install(folder, models)
        self.assertEqual(os.readlink(folder / "current"), "v9.9.9")
        self.assertEqual(Path(os.readlink(self.home / ".local/bin/ollama")), folder / "current/bin/ollama")
        self.assertEqual(self.ollama.installed_folder(), folder)
        env = ic.read_env(self.ollama.env_file)
        self.assertEqual((env["OLLAMA_MODELS"], env["HIP_VISIBLE_DEVICES"]), (str(models), "0"))
        unit = (self.home / ".config/systemd/user/ollama.service").read_text()
        self.assertIn(f'ExecStart="{self.home}/.local/bin/ollama" serve', unit)
        self.assertIn(("enable", "ollama.service"), self.calls)
        self.assertFalse((folder / "downloads").exists())

    def test_change_models_folder_keeps_other_lines(self):
        self.install(self.home / "o", self.home / "m1")
        self.ollama.set_models_folder(self.home / "m2")
        env = ic.read_env(self.ollama.env_file)
        self.assertEqual(env["OLLAMA_MODELS"], str(self.home / "m2"))
        self.assertEqual(env["OLLAMA_HOST"], "127.0.0.1:11434")

    def test_uninstall_keeps_models_even_inside(self):
        folder = self.home / "o"
        self.install(folder, folder / "models")
        (folder / "models/blob").write_text("x")
        self.ollama.uninstall()
        self.assertTrue((folder / "models/blob").exists())
        self.assertFalse((folder / "v9.9.9").exists())
        self.assertFalse((self.home / ".local/bin/ollama").exists())
        self.assertFalse(self.ollama.env_file.exists())

    def test_install_refuses_a_folder_with_other_things(self):
        folder = self.home / "Applications"
        (folder / "SomeApp").mkdir(parents=True)
        with self.assertRaises(RuntimeError):
            self.install(folder, self.home / "m")
        self.assertTrue((folder / "SomeApp").exists())
        self.assertFalse((folder / ic.MARKER).exists())

    def test_reinstall_next_to_the_kept_models(self):
        folder = self.home / "o"
        self.install(folder, folder / "models")
        (folder / "models/blob").write_text("x")
        self.ollama.uninstall()
        self.install(folder, folder / "models")
        self.assertEqual(self.ollama.versions(folder), ["v9.9.9"])

    def test_cleanup_touches_only_what_it_installed(self):
        folder = self.home / "o"
        self.install(folder, self.home / "m")
        (folder / "notes").mkdir()                     # put there by hand after the install
        (folder / "notes/keep.txt").write_text("x")
        (folder / "v0.0.1-hand").mkdir()
        self.assertEqual(self.ollama.versions(folder), ["v9.9.9"])
        self.ollama.uninstall()
        self.assertTrue((folder / "notes/keep.txt").exists())
        self.assertTrue((folder / "v0.0.1-hand").exists())
        self.assertFalse((folder / "v9.9.9").exists())
        self.assertFalse((folder / ic.MARKER).exists())

    def test_install_never_replaces_the_model_folder_or_a_foreign_version(self):
        folder = self.home / "o"
        with self.assertRaises(RuntimeError):
            self.install(folder, folder / "v9.9.9/models")      # the version folder it would replace
        self.assertFalse((self.home / ".local/bin/ollama").exists())
        other = self.home / "p"
        (other).mkdir()
        self.install(other, self.home / "m")
        mark = (other / ic.MARKER).read_text()
        (other / ic.MARKER).write_text(mark.replace('"v9.9.9"', '"v0"'))   # v9.9.9 no longer recorded
        with self.assertRaises(RuntimeError):
            self.install(other, self.home / "m")
        self.assertTrue((other / "v9.9.9/bin/ollama").exists())

    def test_an_old_marker_keeps_its_versions_after_an_update(self):
        folder = self.home / "o"
        self.install(folder, self.home / "m")
        (folder / ic.MARKER).write_text('{"runtime": "ollama"}\n')
        self.ollama.record_version(folder, "v10.0.0")
        self.assertIn("v9.9.9", ic.json.loads((folder / ic.MARKER).read_text())["versions"])

    def test_a_linked_download_folder_is_refused_before_downloading(self):
        folder = self.home / "o"
        self.install(folder, self.home / "m")
        cache = self.home / "cache"
        cache.mkdir()
        (folder / "downloads").symlink_to(cache)
        with self.assertRaises(RuntimeError):
            self.install(folder, self.home / "m")
        self.assertEqual(list(cache.iterdir()), [])

    def test_old_marker_without_a_list(self):
        folder = self.home / "o"
        self.install(folder, self.home / "m")
        (folder / ic.MARKER).write_text('{"runtime": "ollama"}\n')
        (folder / "photos").mkdir()
        self.assertEqual(self.ollama.versions(folder), ["v9.9.9"])

    def test_reinstall_offers_the_earlier_model_folder(self):
        root = self.home / "Models"
        (root / "ollama/blobs").mkdir(parents=True)
        llama = mock.Mock(models_dir=str(root / "llama.cpp-router"))
        # Reorganize's <root>/ollama comes first, before the shared root.
        self.assertEqual(ic.models_suggestions([llama], None, "ollama")[:2], [root / "ollama", root])
        self.assertEqual(ic.models_suggestions([llama], None, "vllm")[0], root)
        self.install(self.home / "o", self.home / "kept")
        self.ollama.uninstall()
        self.assertEqual(ic.models_suggestions([llama], None, "ollama")[0], self.home / "kept")

    def test_hand_install_is_not_touched(self):
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/ollama").symlink_to("/opt/elsewhere/bin/ollama")
        self.assertIsNone(self.ollama.installed_folder())
        with self.assertRaises(RuntimeError):
            self.ollama.uninstall()

    def test_check_folder(self):
        for bad in ("", "relative/path", "/usr/local/x", "/etc/x", "/", "a\nb"):
            with self.assertRaises(ValueError):
                ic.check_folder(bad)
        self.assertEqual(ic.check_folder(str(self.home / "x")), self.home / "x")

    def test_models_root(self):
        self.assertEqual(ic._models_root(Path("/mnt/ai/Models/llama.cpp-router")), Path("/mnt/ai/Models"))

    # HANCORE #14694 (2.3.8): the installer replaced or removed service and settings files of these
    # names without checking that they were its own.

    def unit(self) -> Path:
        return self.home / ".config/systemd/user/ollama.service"

    def test_files_it_writes_start_with_its_owner_line(self):
        self.install(self.home / "o", self.home / "m")
        for path in (self.unit(), self.ollama.env_file):
            self.assertEqual(path.read_text().split("\n", 1)[0], self.ollama.owner_line())
            self.assertIs(self.ollama.owns(path), True)
        self.install(self.home / "o", self.home / "m")              # an update writes them again
        self.ollama.set_models_folder(self.home / "m2")
        self.assertEqual(self.ollama.env_file.read_text().split("\n", 1)[0], self.ollama.owner_line())

    def test_a_foreign_service_or_settings_file_is_never_replaced(self):
        for path in (self.unit(), self.ollama.env_file):
            with self.subTest(path=path.name):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("[Service]\nExecStart=/usr/bin/ollama serve\n")
                with mock.patch.object(ic, "download", side_effect=AssertionError("downloaded")), \
                        self.assertRaises(RuntimeError) as caught:
                    self.ollama.install(self.home / "o", self.home / "m", True, True, ic.Gpu(),
                                        self.fake_release()[0], lambda *a: None, lambda: False)
                self.assertIn("not written by AI Agents Map", str(caught.exception))
                self.assertEqual(path.read_text(), "[Service]\nExecStart=/usr/bin/ollama serve\n")
                self.assertFalse((self.home / "o").exists())         # refused before anything happened
                self.assertEqual(self.calls, [])
                path.unlink()

    def test_a_link_in_their_place_is_foreign(self):
        target = self.home / "elsewhere.env"
        target.write_text(self.ollama.owner_line() + "\n")
        self.ollama.env_file.parent.mkdir(parents=True)
        self.ollama.env_file.symlink_to(target)
        self.assertIs(self.ollama.owns(self.ollama.env_file), False)
        with self.assertRaises(RuntimeError):
            self.install(self.home / "o", self.home / "m")

    def test_uninstall_leaves_foreign_files_and_their_service_alone(self):
        self.install(self.home / "o", self.home / "m")
        mine = "[Service]\nExecStart=/opt/my/ollama serve\n"
        self.unit().write_text(mine)                                  # replaced by the user since
        self.ollama.env_file.write_text("OLLAMA_MODELS=/data\n")
        self.calls.clear()
        self.ollama.uninstall()
        self.assertEqual(self.unit().read_text(), mine)
        self.assertEqual(self.ollama.env_file.read_text(), "OLLAMA_MODELS=/data\n")
        self.assertFalse(any(c[0] in ("stop", "disable") for c in self.calls), self.calls)
        self.assertFalse((self.home / ".local/bin/ollama").exists())  # its own program still goes

    def test_uninstall_without_its_unit_stops_no_service_of_that_name(self):
        self.install(self.home / "o", self.home / "m")
        self.unit().unlink()
        self.calls.clear()
        self.ollama.uninstall()
        self.assertEqual(self.calls, [])

    def test_moving_the_models_never_writes_a_foreign_settings_file(self):
        self.install(self.home / "o", self.home / "m")
        self.ollama.env_file.write_text("OLLAMA_MODELS=/data\n")
        with self.assertRaises(RuntimeError):
            self.ollama.set_models_folder(self.home / "m2")
        self.assertEqual(self.ollama.env_file.read_text(), "OLLAMA_MODELS=/data\n")

    def test_files_an_earlier_version_wrote_are_still_its_own(self):
        self.install(self.home / "o", self.home / "m")
        for path in (self.unit(), self.ollama.env_file):              # as 2.3.7 wrote them: no owner line
            path.write_text(path.read_text().split("\n", 1)[1])
            self.assertIs(self.ollama.owns(path), True)
        self.install(self.home / "o", self.home / "m")
        self.assertEqual(self.unit().read_text().split("\n", 1)[0], self.ollama.owner_line())
        # Not for a unit that starts another program, nor once the install is gone.
        self.unit().write_text(self.unit().read_text().split("\n", 1)[1].replace(
            f'"{self.home}/.local/bin/ollama"', '"/usr/bin/ollama"'))
        self.assertIs(self.ollama.owns(self.unit()), False)
        legacy_env = self.ollama.env_file.read_text().split("\n", 1)[1]
        self.ollama.env_file.write_text(legacy_env)
        (self.home / ".local/bin/ollama").unlink()
        self.assertIs(self.ollama.owns(self.ollama.env_file), False)


class DeclaredInstallTest(unittest.TestCase):
    """ic.Declared: an install an add-on describes as data (harnesses.Download)."""

    def spec(self, **changes):
        from harnesses import Download
        base = dict(repo="acme/llm", assets=(("vulkan", r"llm-.*-vulkan-x64\.tar\.gz"), ("cpu", r"llm-.*-cpu-x64\.tar\.gz")),
                    binary="bin/llm-server", command="llm-server", gpu_builds=(("amd", "vulkan"),),
                    service=("{binary}", "--host", "{host}", "--port", "{port}", "--models", "{models}"),
                    address="127.0.0.1:8090", env=(("LLM_MODELS", "{models}"),), models_env="LLM_MODELS")
        base.update(changes)
        return Download(**base)

    def test_bad_data_is_refused(self):
        for bad in (dict(repo="not a repo"), dict(binary="../../etc/passwd"), dict(binary="/usr/bin/x"),
                    dict(service=("{binary}", "$(rm -rf ~)")), dict(service=("{binary}", "{secret}")),
                    dict(env=(("lower", "x"),)), dict(address="0.0.0.0:80"), dict(assets=(("x", "("),)),
                    dict(models_env="OTHER")):
            with self.assertRaises((ValueError, re.error), msg=str(bad)):
                ic.check_download(self.spec(**bad))

    def test_add_on_downloads_install_nothing(self):
        inst = ic.Declared("acme", "Acme LLM", self.spec(), True)
        self.assertFalse(inst.can_install)
        with mock.patch.object(netfetch, "fetch", side_effect=AssertionError("no network")), \
                self.assertRaises(RuntimeError):
            inst.latest(ic.Gpu())

    def test_service_from_data(self):
        inst = ic.Declared("acme", "Acme LLM", self.spec(), True)
        unit = inst.unit_text(Path("/mnt/ai/Models"))
        self.assertIn("--host 127.0.0.1 --port 8090 --models /mnt/ai/Models", unit)
        self.assertIn("Description=Acme LLM (installed by AI Agents Map)", unit)
        self.assertEqual(inst.service, "acme-ai-agents-map")
        self.assertIn("LLM_MODELS=/mnt/ai/Models", inst.env_text(Path("/mnt/ai/Models"), None))


if __name__ == "__main__":
    unittest.main()


    def test_sha512_checksums_are_checked_too(self):
        import hashlib
        path = self.home / "blob"
        path.write_bytes(b"antigravity")
        sha512 = hashlib.sha512(b"antigravity").hexdigest()
        self.assertEqual(ic.sha256_of(path, sha512), sha512)            # 128 digits: SHA-512
        self.assertEqual(ic.sha256_of(path), hashlib.sha256(b"antigravity").hexdigest())
        kept = ic.Release.from_json({"version": "v1", "assets": [["a.tar.gz", "https://x/a.tar.gz", 0]],
                                     "digests": {"a.tar.gz": sha512, "b": "z" * 128}})
        self.assertEqual(kept.digests, {"a.tar.gz": sha512})
        # A kept download is only reused when it matches its SHA-512; else it is downloaded again.
        src = self.home / "src"
        src.mkdir()
        (src / "antigravity").write_text("#!/bin/sh\necho 1.4.0\n")
        archive = self.home / "cli_linux_x64.tar.gz"
        import tarfile
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(src / "antigravity", arcname="antigravity")
        digest = hashlib.sha512(archive.read_bytes()).hexdigest()
        release = ic.Release("v1.4.0", [(archive.name, "https://storage.googleapis.com/x", 0)], {archive.name: digest})
        folder = self.home / "agy"
        (folder / "downloads").mkdir(parents=True)
        (folder / "downloads" / archive.name).write_bytes(archive.read_bytes())
        with mock.patch.object(ic, "download") as download:
            ic.Agy().install(folder, None, False, False, ic.Gpu(), release, lambda *a: None, lambda: False)
        download.assert_not_called()                                    # matched: kept
        self.assertEqual(Path(os.readlink(self.home / ".local/bin/agy")), folder / "current/antigravity")
        self.assertEqual(ic.Agy().current_version(), "v1.4.0")
        (folder / "downloads").mkdir()
        (folder / "downloads" / archive.name).write_bytes(b"tampered")

        def fake_download(url, target, size, progress, cancelled, done_before=0, total=0, sha256=""):
            self.assertEqual(sha256, digest)                            # handed on to be checked
            target.write_bytes(archive.read_bytes())

        with mock.patch.object(ic, "download", fake_download):
            ic.Agy().install(folder, None, False, False, ic.Gpu(), release, lambda *a: None, lambda: False)


class LlamaInstallTest(InstallTest):
    def test_llamacpp_flatten_env_unit_and_preset(self):
        inst = ic.LlamaCpp()
        inst.env_file = self.home / ".config/llama.cpp/server.env"
        src = self.home / "src2/llama-b1"
        src.mkdir(parents=True)
        (src / "llama-server").write_text("#!/bin/sh\n")
        archive = self.home / "llama.tgz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(src, arcname="llama-b1")
        release = ic.Release("b1-vulkan", [("llama.tgz", "https://example.invalid/l", archive.stat().st_size)],
                             {"llama.tgz": ic.sha256_of(archive)})

        def fake_download(url, target, size, progress, cancelled, done_before=0, total=0, sha256=""):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read_bytes())

        with mock.patch.object(ic, "download", fake_download), \
                mock.patch.object(ic, "HOME", self.home):
            inst.install(self.home / "llama", self.home / "Models", False, False, ic.Gpu("amd", index=0, count=2),
                         release, lambda *a: None, lambda: False)
        self.assertTrue((self.home / "llama/b1-vulkan/llama-server").exists())
        self.assertEqual(inst.installed_folder(), self.home / "llama")
        self.assertEqual(ic.read_env(inst.env_file)["LLAMA_ARG_MODELS_DIR"], str(self.home / "Models"))
        unit = (self.home / ".config/systemd/user/llama-server.service").read_text()
        self.assertIn("--models-preset", unit)
        lines = unit.splitlines()
        self.assertIn(ic.LLAMA_START_PRE, lines)
        self.assertLess(lines.index(ic.LLAMA_START_PRE), next(i for i, l in enumerate(lines)
                                                              if l.startswith("ExecStart=")))
        self.assertLess(lines.index("StartLimitBurst=5"), lines.index("[Service]"))
        self.assertIn("StartLimitIntervalSec=120", lines)
        self.assertFalse(ic.migrate_llama_unit())                      # nothing missing in a new unit
        self.assertEqual(ic.guard_llama_unit_text(unit), unit)

    OLD_UNIT = ("# Written by AI Agents Map (ubruckhaus.ai-agents-map) for llamacpp: it replaces or removes only "
                "files that start with this line.\n[Unit]\nDescription={desc}\nAfter=network.target\n\n"
                "[Service]\nType=exec\nEnvironmentFile=/h/.config/llama.cpp/server.env\n# a comment\n"
                "ExecStart=\"/h/.local/bin/llama-server\" --models-preset \"/h/m.ini\" --gpu-layers 20\n"
                "Restart=on-failure\nRestartSec=3\n\n[Install]\nWantedBy=default.target\n")

    def test_migrate_adds_only_missing_lines(self):
        self.assertEqual(ic.LLAMA_START_PRE, "ExecStartPre=/bin/sh -c 'test -z \"$$LLAMA_ARG_MODELS_DIR\" || "
                                             "test -d \"$$LLAMA_ARG_MODELS_DIR\" || mkdir -- \"$$LLAMA_ARG_MODELS_DIR\"'")
        self.assertEqual(ic.LLAMA_START_LIMITS, ("StartLimitIntervalSec=120", "StartLimitBurst=5"))
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        for desc in ("llama.cpp model router (installed by AI Agents Map)", "llama.cpp (installed by Asterism)",
                     "llama.cpp model router (installed by Maprisma)"):
            old = self.OLD_UNIT.format(desc=desc)
            unit.write_text(old)
            self.calls.clear()
            self.assertTrue(ic.migrate_llama_unit())
            new = unit.read_text()
            self.assertIn(("daemon-reload",), self.calls)
            self.assertEqual([l for l in new.splitlines() if l not in (ic.LLAMA_START_PRE, *ic.LLAMA_START_LIMITS)],
                             old.splitlines())                              # every other line as it was
            lines = new.splitlines()
            self.assertEqual(lines[lines.index(ic.LLAMA_START_PRE) + 1], "ExecStart=\"/h/.local/bin/llama-server\" "
                                                                        "--models-preset \"/h/m.ini\" --gpu-layers 20")
            self.assertEqual(lines[lines.index("[Unit]") + 3:lines.index("[Unit]") + 5], list(ic.LLAMA_START_LIMITS))
            self.assertEqual(ic.LlamaCpp().owns(unit) is not False, True)
            self.assertFalse(ic.migrate_llama_unit())                       # idempotent
            self.assertEqual(unit.read_text(), new)

    def test_migrate_specifiers_tabs_and_crlf(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = ("[Unit]\r\nDescription=AI Agents Map connected local AI: llama.cpp\r\n\r\n[Service]\r\n"
               "EnvironmentFile=%h/.config/llama.cpp/server.env\r\n# 100% local\r\n"
               "ExecStart=\"%h/.local/bin/llama-server\"\t--models-dir %h/m\r\nRestart=on-failure\r\n\r\n"
               "[Install]\r\nWantedBy=default.target\r\n")
        unit.write_bytes(old.encode())
        unit.chmod(0o640)
        self.assertTrue(ic.migrate_llama_unit())
        new = unit.read_bytes().decode()
        self.assertEqual(new.count("\n"), new.count("\r\n"))              # CRLF kept, no mixed endings
        self.assertIn(ic.LLAMA_START_PRE + "\r\nExecStart=\"%h/.local/bin/llama-server\"\t--models-dir", new)
        self.assertIn("Description=AI Agents Map connected local AI: llama.cpp\r\nStartLimitIntervalSec=120\r\n"
                      "StartLimitBurst=5\r\n\r\n[Service]", new)
        self.assertEqual([l for l in new.split("\r\n") if l not in (ic.LLAMA_START_PRE, *ic.LLAMA_START_LIMITS)],
                         old.split("\r\n"))
        self.assertEqual(unit.stat().st_mode & 0o777, 0o640)
        self.assertFalse(ic.migrate_llama_unit())

    def test_migrate_crlf_without_a_last_line_break(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        cases = {
            "[Service]\r\nExecStart=/x/llama-server\r\n[Unit]\r\nDescription=llama (installed by Maprisma)":
                "[Service]\r\n" + ic.LLAMA_START_PRE + "\r\nExecStart=/x/llama-server\r\n[Unit]\r\n"
                "Description=llama (installed by Maprisma)\r\nStartLimitIntervalSec=120\r\nStartLimitBurst=5",
            "[Unit]\r\nDescription=llama (installed by Maprisma)\r\n[Service]\r\nType=exec":
                "[Unit]\r\nDescription=llama (installed by Maprisma)\r\nStartLimitIntervalSec=120\r\n"
                "StartLimitBurst=5\r\n[Service]\r\nType=exec\r\n" + ic.LLAMA_START_PRE,
            "[Unit]\nDescription=llama (installed by Maprisma)\n[Service]\nType=exec":
                "[Unit]\nDescription=llama (installed by Maprisma)\nStartLimitIntervalSec=120\n"
                "StartLimitBurst=5\n[Service]\nType=exec\n" + ic.LLAMA_START_PRE,
        }
        for old, want in cases.items():
            self.assertEqual(ic.guard_llama_unit_text(old), want)
            unit.write_bytes(old.encode())
            self.assertTrue(ic.migrate_llama_unit(), old)
            self.assertEqual(unit.read_bytes().decode(), want)
            self.assertFalse(ic.migrate_llama_unit())

    def test_migrate_without_a_unit_section_keeps_the_owner_line(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        llama = ic.LlamaCpp()
        old = (llama.owner_line() + "\n# note\n\n[Service]\nDescription=llama.cpp (installed by AI Agents Map)\n"
               "ExecStart=/x/llama-server\n")
        unit.write_text(old)
        self.assertTrue(ic.migrate_llama_unit())
        new = unit.read_text()
        self.assertEqual(new.split("\n")[0], llama.owner_line())
        self.assertTrue(llama.owns(unit))
        self.assertIn("# note\n\n[Unit]\nStartLimitIntervalSec=120\nStartLimitBurst=5\n\n[Service]", new)
        self.assertTrue(ic._only_added(old, new))
        self.assertFalse(ic._only_added(old, new.replace("ExecStart=/x", "ExecStart=/y")))

    def test_migrate_keeps_own_limits_and_foreign_units(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        mine = self.OLD_UNIT.format(desc="llama.cpp (installed by Maprisma)").replace(
            "After=network.target\n", "After=network.target\nStartLimitBurst=10\n")
        unit.write_text(mine)
        self.assertTrue(ic.migrate_llama_unit())
        text = unit.read_text()
        self.assertIn("StartLimitBurst=10", text)
        self.assertNotIn("StartLimitBurst=5", text)
        self.assertIn("StartLimitIntervalSec=120", text)
        self.assertEqual(text.count(ic.LLAMA_START_PRE), 1)
        for desc in ("my own llama", "llama.cpp for Maprisma", "Asterism-like llama", "AI Agents Map connected local AI: x"):
            unit.write_text(self.OLD_UNIT.format(desc=desc))
            self.assertFalse(ic.migrate_llama_unit(), desc)                 # only the shared owner rule
        unit.write_text(self.OLD_UNIT.format(desc="llama.cpp (installed by Asterism)").replace(
            "After=network.target\n", "After=network.target\nStartLimitInterval=60\n").replace(
            "RestartSec=3\n", "RestartSec=3\nStartLimitBurst = 9\n"))
        self.assertTrue(ic.migrate_llama_unit())                            # the old interval key counts
        text = unit.read_text()
        self.assertNotIn("StartLimitIntervalSec", text)
        self.assertNotIn("StartLimitBurst=5", text)
        self.assertIn(ic.LLAMA_START_PRE, text)
        foreign = self.OLD_UNIT.format(desc="my own llama")
        unit.write_text(foreign)
        self.assertFalse(ic.migrate_llama_unit())
        self.assertEqual(unit.read_text(), foreign)
        unit.unlink()
        self.assertFalse(ic.migrate_llama_unit())                           # none there
        unit.write_text(mine.replace("[Service]\n", "[Service]\nExecStartPre = /bin/sh -c 'mkdir -p \"${LLAMA_ARG_MODELS_DIR}\"'\n"))
        self.assertTrue(ic.migrate_llama_unit())            # the limits only: its own models-dir step counts
        self.assertNotIn(ic.LLAMA_START_PRE, unit.read_text())
        unit.unlink()
        target = self.home / "elsewhere.service"
        target.write_text(self.OLD_UNIT.format(desc="x (installed by Maprisma)"))
        unit.symlink_to(target)
        self.assertFalse(ic.migrate_llama_unit())                           # a link stays
        self.assertNotIn(ic.LLAMA_START_PRE, target.read_text())

    def test_llama_unit_migration_plan_is_read_only(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = self.OLD_UNIT.format(desc="llama.cpp model router (installed by AI Agents Map)")
        unit.write_text(old)
        self.calls.clear()
        plan = ic.llama_unit_migration_plan()
        self.assertIsNotNone(plan)
        path, before, after = plan
        self.assertEqual(path, unit)
        self.assertEqual(before, old)
        self.assertIn(ic.LLAMA_START_PRE, after)
        self.assertEqual(unit.read_text(), old)                             # untouched on disk
        self.assertEqual(self.calls, [])                                    # no systemctl reload

    def test_migrate_rejects_intervening_edit_since_preview(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = self.OLD_UNIT.format(desc="llama.cpp model router (installed by AI Agents Map)")
        unit.write_text(old)
        plan = ic.llama_unit_migration_plan()
        self.assertIsNotNone(plan)
        edited = old + "# user customization added after preview\n"
        unit.write_text(edited)
        self.calls.clear()
        with self.assertRaises(RuntimeError):
            ic.migrate_llama_unit(expected_old=plan[1])
        self.assertEqual(unit.read_text(), edited)                          # user edit preserved
        self.assertEqual(self.calls, [])                                    # no daemon-reload

    def test_migrate_rejects_intervening_edit_during_replace(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = self.OLD_UNIT.format(desc="llama.cpp model router (installed by AI Agents Map)")
        unit.write_text(old)
        edited = old + "# concurrent edit during migration\n"
        real_read = ic._read_regular_in_dir
        reads = [0]

        def racing_read(dir_fd, name, limit=256 * 1024):
            reads[0] += 1
            if reads[0] == 2:
                unit.write_text(edited)                                     # simulate concurrent edit before replace
            return real_read(dir_fd, name, limit)

        self.calls.clear()
        with mock.patch.object(ic, "_read_regular_in_dir", side_effect=racing_read):
            with self.assertRaises(RuntimeError):
                ic.migrate_llama_unit(expected_old=old)
        self.assertEqual(unit.read_text(), edited)
        self.assertEqual(self.calls, [])
        self.assertEqual([p.name for p in unit.parent.iterdir()], ["llama-server.service"])  # no stray temp file

    def test_apply_llama_unit_migration_backup_undo_and_failure_cleanup(self):
        import connect
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = self.OLD_UNIT.format(desc="llama.cpp model router (installed by AI Agents Map)")
        unit.write_text(old)
        unit.chmod(0o640)
        backups = self.home / "backups"
        self.calls.clear()
        backup, reload_err = ic.apply_llama_unit_migration(old, backup_root=backups)
        self.assertEqual(reload_err, "")
        self.assertTrue(backup.is_dir())
        self.assertEqual((backup / "manifest.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual((backup / "0-llama-server.service").stat().st_mode & 0o777, 0o600)
        self.assertEqual(unit.stat().st_mode & 0o777, 0o640)
        self.assertIn(ic.LLAMA_START_PRE, unit.read_text())
        self.assertIn(("daemon-reload",), self.calls)
        restored = connect.undo(backup)
        self.assertEqual(restored, [unit])
        self.assertEqual(unit.read_text(), old)
        self.assertEqual(unit.stat().st_mode & 0o777, 0o640)
        # Intervening edit before apply leaves no backup behind and preserves edit
        edited = old + "# custom line\n"
        unit.write_text(edited)
        before_count = len(list(backups.iterdir()))
        with self.assertRaises(RuntimeError):
            ic.apply_llama_unit_migration(old, backup_root=backups)
        self.assertEqual(unit.read_text(), edited)
        self.assertEqual(len(list(backups.iterdir())), before_count)

    def test_migrate_rejects_edit_at_replacement_boundary(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = self.OLD_UNIT.format(desc="llama.cpp model router (installed by AI Agents Map)")
        unit.write_text(old)
        edited = old + "# saved right at rename boundary\n"
        real_exchange = ic._rename_exchange
        first = [True]

        def racing_exchange(dir_fd, src, dst):
            if first[0]:
                first[0] = False
                unit.write_text(edited)                                     # race right before renameat2
            return real_exchange(dir_fd, src, dst)

        self.calls.clear()
        with mock.patch.object(ic, "_rename_exchange", side_effect=racing_exchange):
            with self.assertRaises(RuntimeError):
                ic.migrate_llama_unit(expected_old=old)
        self.assertEqual(unit.read_text(), edited)                          # boundary edit restored!
        self.assertEqual(self.calls, [])
        self.assertEqual([p.name for p in unit.parent.iterdir()], ["llama-server.service"])

    def test_apply_keeps_backup_when_reload_fails_and_undo_preserves_crlf(self):
        import connect
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = ("[Unit]\r\nDescription=llama.cpp (installed by AI Agents Map)\r\n\r\n"
               "[Service]\r\nExecStart=/h/.local/bin/llama-server\r\n")
        unit.write_bytes(old.encode("utf-8"))
        backups = self.home / "backups"
        with mock.patch.object(ic, "_systemctl", return_value=(False, "systemd bus busy")):
            backup, reload_err = ic.apply_llama_unit_migration(old, backup_root=backups)
        self.assertTrue(backup.is_dir())                                    # backup kept after commit
        self.assertIn("systemd bus busy", reload_err)
        self.assertIn(ic.LLAMA_START_PRE + "\r\n", unit.read_bytes().decode("utf-8"))
        restored = connect.undo(backup)
        self.assertEqual(restored, [unit])
        self.assertEqual(unit.read_bytes(), old.encode("utf-8"))            # CRLF preserved byte-for-byte

    def test_guard_skips_commented_continuation_before_real_execstart(self):
        old = (
            "[Unit]\nDescription=llama.cpp (installed by AI Agents Map)\n\n"
            "[Service]\n"
            "Environment=FOO=bar \\\n"
            "# comment inside continuation\n"
            "[router] \\\n"
            "ExecStartPre=LLAMA_ARG_MODELS_DIR \\\n"
            "ExecStart=/not/a/directive\n"
            "ExecStart=/h/.local/bin/llama-server\n"
        )
        new = ic.guard_llama_unit_text(old)
        lines = new.splitlines()
        guard_idx = lines.index(ic.LLAMA_START_PRE)
        self.assertEqual(lines[guard_idx - 1], "ExecStart=/not/a/directive")
        self.assertEqual(lines[guard_idx + 1], "ExecStart=/h/.local/bin/llama-server")

    def test_failed_rollback_and_second_save_retain_recovery_files(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = self.OLD_UNIT.format(desc="llama.cpp model router (installed by AI Agents Map)")
        unit.write_text(old)
        edit1 = old + "# edit 1 at boundary\n"
        edit2 = old + "# edit 2 before rollback\n"
        real_exchange = ic._rename_exchange

        # Case 1: rollback exchange fails — displaced edit1 is preserved at recovery file
        call = [0]

        def fail_rollback(dir_fd, src, dst):
            call[0] += 1
            if call[0] == 1:
                unit.write_text(edit1)
                return real_exchange(dir_fd, src, dst)
            raise OSError("simulated rollback failure")

        with mock.patch.object(ic, "_rename_exchange", side_effect=fail_rollback):
            with self.assertRaises(RuntimeError) as ctx:
                ic.migrate_llama_unit(expected_old=old)
        self.assertIn("displaced file is kept at", str(ctx.exception))
        recovery = [p for p in unit.parent.iterdir() if p.name != "llama-server.service"]
        self.assertEqual(len(recovery), 1)
        self.assertEqual(recovery[0].read_text(), edit1)
        recovery[0].unlink()

        # Case 2: second save lands before rollback — both edit1 and edit2 are retained
        unit.write_text(old)
        call[0] = 0

        def second_save_before_rollback(dir_fd, src, dst):
            call[0] += 1
            if call[0] == 1:
                unit.write_text(edit1)
                return real_exchange(dir_fd, src, dst)
            unit.write_text(edit2)
            return real_exchange(dir_fd, src, dst)

        with mock.patch.object(ic, "_rename_exchange", side_effect=second_save_before_rollback):
            with self.assertRaises(RuntimeError) as ctx:
                ic.migrate_llama_unit(expected_old=old)
        self.assertIn("both versions kept", str(ctx.exception))
        self.assertEqual(unit.read_text(), edit1)
        recovery = [p for p in unit.parent.iterdir() if p.name != "llama-server.service"]
        self.assertEqual(len(recovery), 1)
        self.assertEqual(recovery[0].read_text(), edit2)
        recovery[0].unlink()

    def test_checked_undo_preserves_crlf_and_rejects_concurrent_edit(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = ("[Unit]\r\nDescription=llama.cpp (installed by AI Agents Map)\r\n\r\n"
               "[Service]\r\nExecStart=/h/.local/bin/llama-server\r\n")
        unit.write_bytes(old.encode("utf-8"))
        unit.chmod(0o640)
        backups = self.home / "backups"
        # Reload raising RuntimeError still keeps the Undo backup
        with mock.patch.object(ic, "_systemctl", side_effect=RuntimeError("thread spawn failed")):
            backup, err = ic.apply_llama_unit_migration(old, backup_root=backups)
        self.assertTrue(backup.is_dir())
        self.assertIn("thread spawn failed", err)
        restored, undo_err = ic.undo_llama_unit_migration(backup)
        self.assertTrue(restored)
        self.assertEqual(undo_err, "")
        self.assertEqual(unit.read_bytes(), old.encode("utf-8"))
        self.assertEqual(unit.stat().st_mode & 0o777, 0o640)
        # Re-apply, then simulate a user edit before Undo: Undo leaves the user edit untouched
        backup2, _ = ic.apply_llama_unit_migration(old, backup_root=backups)
        edited = unit.read_text() + "# edited after migration\n"
        unit.write_text(edited)
        restored2, _ = ic.undo_llama_unit_migration(backup2)
        self.assertFalse(restored2)
        self.assertEqual(unit.read_text(), edited)

    def test_migrate_refuses_when_rename_exchange_unavailable(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = self.OLD_UNIT.format(desc="llama.cpp model router (installed by AI Agents Map)")
        unit.write_text(old)
        self.calls.clear()
        with mock.patch.object(ic, "_rename_exchange", return_value=False):
            with self.assertRaises(RuntimeError):
                ic.migrate_llama_unit(expected_old=old)
        self.assertEqual(unit.read_text(), old)
        self.assertEqual(self.calls, [])
        self.assertEqual([p.name for p in unit.parent.iterdir()], ["llama-server.service"])

    def test_apply_respects_provider_update_rule_and_post_commit_unlink_warning(self):
        unit = self.home / ".config/systemd/user/llama-server.service"
        unit.parent.mkdir(parents=True)
        old = self.OLD_UNIT.format(desc="llama.cpp model router (installed by AI Agents Map)")
        unit.write_text(old)
        backups = self.home / "backups"
        denied = [{"action": "update", "category": "providers", "item": "llamacpp", "agent": "*", "effect": "deny"}]
        with self.assertRaises(PermissionError):
            ic.apply_llama_unit_migration(old, backup_root=backups, rules=denied)
        self.assertEqual(unit.read_text(), old)
        # Post-commit unlink failure keeps backup and still reloads systemd
        self.calls.clear()
        with mock.patch.object(ic.os, "unlink", side_effect=OSError("simulated EIO")):
            backup, warn = ic.apply_llama_unit_migration(old, backup_root=backups)
        self.assertTrue(backup.is_dir())
        self.assertIn("simulated EIO", warn)
        self.assertIn(ic.LLAMA_START_PRE, unit.read_text())
        self.assertIn(("daemon-reload",), self.calls)

    def test_sync_provider_watch_does_not_call_migrate_llama_unit(self):
        src = (Path(__file__).resolve().parent.parent / "ai_popup.py").read_text(encoding="utf-8")
        self.assertNotIn("install_ctl.migrate_llama_unit", src)

    def test_llamacpp_cuda_two_archives(self):
        inst = ic.LlamaCpp()
        inst.env_file = self.home / ".config/llama.cpp/server.env"
        archives = {}
        for name, top, file in (("llama.tgz", "llama-b1", "llama-server"),
                                ("cudart.tgz", "cudart-llama-b1", "libcudart.so.12")):
            src = self.home / "src3" / top
            src.mkdir(parents=True)
            (src / file).write_text("x\n")
            archives[name] = self.home / name
            with tarfile.open(archives[name], "w:gz") as tar:
                tar.add(src, arcname=top)
        release = ic.Release("b1-cuda", [(n, "https://example.invalid/" + n, a.stat().st_size) for n, a in archives.items()],
                             {n: ic.sha256_of(a) for n, a in archives.items()})

        def fake_download(url, target, size, progress, cancelled, done_before=0, total=0, sha256=""):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archives[target.name].read_bytes())

        with mock.patch.object(ic, "download", fake_download), \
                mock.patch.object(ic, "HOME", self.home):
            inst.install(self.home / "llama", self.home / "Models", False, False, ic.Gpu("nvidia", index=0, count=1),
                         release, lambda *a: None, lambda: False)
        self.assertTrue((self.home / "llama/b1-cuda/llama-server").exists())
        self.assertTrue((self.home / "llama/b1-cuda/libcudart.so.12").exists())

    def test_detect_gpu_nvidia_vram_from_nvidia_smi(self):
        """The NVIDIA driver has no mem_info_vram_total; the Intel chip beside it is not the name."""
        drm = self.home / "drm"
        for card, vendor, slot in (("card1", "0x10de", "0000:01:00.0"), ("card2", "0x8086", "0000:00:02.0")):
            dev = self.home / "pci" / slot
            dev.mkdir(parents=True)
            (dev / "vendor").write_text(vendor + "\n")
            (drm / card).mkdir(parents=True)
            (drm / card / "device").symlink_to(dev)
        lspci = (b"00:02.0 VGA compatible controller: Intel Corporation TigerLake-H GT1 [UHD Graphics]\n"
                 b"01:00.0 3D controller: NVIDIA Corporation TU117GLM [T1200 Laptop GPU]\n")

        def fake_output(argv, **_kw):
            return (b"00000000:01:00.0, 4096\n", True) if argv[0] == "nvidia-smi" else (lspci, True)

        real_path = ic.Path
        with mock.patch.object(ic, "Path", lambda p: drm if p == "/sys/class/drm" else real_path(p)), \
                mock.patch.object(ic.ai_core, "read_bounded_output", fake_output):
            gpu = ic.detect_gpu()
        self.assertEqual((gpu.vendor, gpu.vram), ("nvidia", 4096 * 1024 ** 2))
        self.assertIn("T1200", gpu.name)

    def test_llamacpp_unpack_blocks_post_flatten_symlink_escape(self):
        inst = ic.LlamaCpp()
        archive = self.home / "escape.tgz"
        with tarfile.open(archive, "w:gz") as tar:
            info = tarfile.TarInfo("llama-b1/escape")
            info.type = tarfile.SYMTYPE
            info.linkname = ".."
            tar.addfile(info)
        dest = self.home / "llama/b1-cuda"
        dest.mkdir(parents=True)
        with self.assertRaises(RuntimeError):
            inst.unpack(archive, dest)

    def test_llamacpp_unpack_ignores_preexisting_staging_symlink_and_keeps_valid_symlinks(self):
        inst = ic.LlamaCpp()
        dest = self.home / "llama/b1-cuda"
        other = dest / "other"
        other.mkdir(parents=True)
        # Even if a previous archive left a symlink at the old staging path, unpack uses a private temp dir.
        (dest / ".cudart.tgz.unpack").symlink_to("other")
        archive = self.home / "cudart.tgz"
        with tarfile.open(archive, "w:gz") as tar:
            data = b"so\n"
            f = tarfile.TarInfo("cudart-b1/libcudart.so.12.8")
            f.size = len(data)
            tar.addfile(f, io.BytesIO(data))
            link = tarfile.TarInfo("cudart-b1/libcudart.so.12")
            link.type = tarfile.SYMTYPE
            link.linkname = "libcudart.so.12.8"
            tar.addfile(link)
        inst.unpack(archive, dest)
        self.assertTrue((dest / "libcudart.so.12.8").exists())
        self.assertTrue((dest / "libcudart.so.12").is_symlink())
        self.assertEqual(list(other.iterdir()), [])

    def test_nvidia_vram_skips_malformed_values(self):
        bad = b"00000000:01:00.0, inf\n00000000:02:00.0, -512\n00000000:03:00.0, 8192\n"
        with mock.patch.object(ic.ai_core, "read_bounded_output", return_value=(bad, True)):
            self.assertEqual(ic._nvidia_vram(), {"0000:03:00.0": 8192 * 1024 ** 2})

    def test_default_builds(self):
        llama = ic.LlamaCpp()
        self.assertEqual(llama.default_build(ic.Gpu("nvidia")), "cuda")
        self.assertEqual(llama.default_build(ic.Gpu("cpu")), "cpu")
        self.assertIn(llama.default_build(ic.Gpu("amd")), ("vulkan", "rocm"))

    def test_vllm_refuses_amd(self):
        with self.assertRaises(RuntimeError):
            ic.Vllm().latest(ic.Gpu("amd"))


class FakeCurl:
    """Stands in for curl: writes the given bytes (from -C's offset on) to its standard output,
    the staging file download() opened; it is never given a path to open."""
    def __init__(self, body: bytes):
        self.body = body
        self.argv = None

    def __call__(self, argv, stdout=None, **_kw):
        assert "-o" not in argv and "--output" not in argv
        self.argv = argv
        start = int(argv[argv.index("-C") + 1]) if "-C" in argv else 0
        os.write(stdout, self.body[start:])
        proc = mock.Mock(returncode=0)
        proc.poll.return_value = 0
        return proc


class IntegrityTest(unittest.TestCase):
    """Every downloaded program is bound to the SHA-256 its release lists before
    anything unpacks or runs it; without a checksum nothing is downloaded."""
    GOOD = b"genuine release bytes"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        import hashlib
        self.digest = hashlib.sha256(self.GOOD).hexdigest()

    def fetch(self, body: bytes) -> Path:
        target = self.home / "downloads/app.AppImage"
        with mock.patch.object(ic.subprocess, "Popen", FakeCurl(body)):
            ic.download("https://example.invalid/app", target, len(self.GOOD), lambda *a: None, lambda: False,
                        sha256=self.digest)
        return target

    def test_matching_bytes_are_kept(self):
        self.assertEqual(self.fetch(self.GOOD).read_bytes(), self.GOOD)

    def test_substituted_same_size_download_is_refused(self):
        evil = b"x" * len(self.GOOD)
        with self.assertRaises(RuntimeError):
            self.fetch(evil)
        self.assertEqual(list((self.home / "downloads").iterdir()), [])   # neither the file nor the .part

    def test_planted_link_at_the_part_name_is_not_followed(self):
        downloads = self.home / "downloads"
        downloads.mkdir()
        victim = self.home / "victim.txt"
        victim.write_bytes(b"keep")
        ic.staging_path(downloads / "app.AppImage", self.digest).symlink_to(victim)
        with self.assertRaises(RuntimeError):
            self.fetch(self.GOOD)
        self.assertEqual(victim.read_bytes(), b"keep")
        self.assertFalse((downloads / "app.AppImage").exists())

    def test_part_file_with_a_second_name_is_not_resumed(self):
        downloads = self.home / "downloads"
        downloads.mkdir()
        other = self.home / "elsewhere"
        other.write_bytes(b"gen")
        os.link(other, ic.staging_path(downloads / "app.AppImage", self.digest))
        with self.assertRaises(RuntimeError):
            self.fetch(self.GOOD)
        self.assertEqual(other.read_bytes(), b"gen")

    def test_own_part_file_resumes_at_its_size(self):
        downloads = self.home / "downloads"
        downloads.mkdir()
        ic.staging_path(downloads / "app.AppImage", self.digest).write_bytes(self.GOOD[:7])
        curl = FakeCurl(self.GOOD)
        target = downloads / "app.AppImage"
        with mock.patch.object(ic.subprocess, "Popen", curl):
            ic.download("https://example.invalid/app", target, len(self.GOOD), lambda *a: None, lambda: False,
                        sha256=self.digest)
        self.assertEqual(curl.argv[curl.argv.index("-C") + 1], "7")
        self.assertEqual(target.read_bytes(), self.GOOD)

    def test_planted_link_at_the_target_does_not_count_as_downloaded(self):
        link = self.home / "model.gguf"
        real = self.home / "someone-elses.gguf"
        real.write_bytes(b"x" * 10)
        link.symlink_to(real)
        self.assertFalse(ic.own_regular_file(link))
        plain = self.home / "mine.gguf"
        plain.write_bytes(b"x")
        self.assertTrue(ic.own_regular_file(plain))

    def test_every_release_is_the_one_pinned_in_the_source(self):
        import release_pins
        gpus = [ic.Gpu("nvidia"), ic.Gpu("amd"), ic.Gpu("cpu")]
        cases = [(ic.Ollama(), "ollama", [""]), (ic.LlamaCpp(), "llamacpp", ["vulkan", "rocm", "cuda", "cpu"]),
                 (ic.KoboldCpp(), "koboldcpp", ["vulkan", "cuda", "cpu"]), (ic.Jan(), "jan", [""])]
        with mock.patch.object(netfetch, "fetch", side_effect=AssertionError("no network")):
            for inst, key, builds in cases:
                repo, tag, pinned = release_pins.GITHUB[key]
                for build in builds:
                    release = inst.latest(gpus[0], build) if build else inst.latest(gpus[0])
                    self.assertTrue(release.version.startswith(tag), (key, build))
                    for name, url, size in release.assets:
                        self.assertEqual(url, f"https://github.com/{repo}/releases/download/{tag}/{name}")
                        self.assertGreater(size, 0)
                        self.assertRegex(release.digests[name], r"^[0-9a-f]{64}$")
            self.assertEqual([a[0] for a in ic.Ollama().latest(ic.Gpu("amd")).assets],
                             ["ollama-linux-amd64.tar.zst", "ollama-linux-amd64-rocm.tar.zst"])
            self.assertEqual(len(ic.LlamaCpp().latest(ic.Gpu("nvidia"), "cuda").assets), 2)   # + CUDA runtime
            with mock.patch.object(ic.os, "uname", return_value=mock.Mock(machine="x86_64")):
                mise = ic.Mise().latest(ic.Gpu())
            self.assertTrue(mise.assets[0][0].endswith("linux-x64-musl.tar.gz"))

    def test_pins_are_complete_and_well_formed(self):
        import release_pins
        for key, (repo, tag, builds) in release_pins.GITHUB.items():
            self.assertRegex(repo, r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
            self.assertTrue(ic.NAME_RE.fullmatch(tag), key)
            for build, files in builds.items():
                for name, size, digest in files:
                    self.assertTrue(ic.NAME_RE.fullmatch(name), name)
                    self.assertRegex(digest, r"^sha256:[0-9a-f]{64}$")
        version, files = release_pins.AGY
        for url, digest in files.values():
            self.assertTrue(url.startswith(ic.Agy.DOWNLOADS))
            self.assertRegex(digest, r"^sha512:[0-9a-f]{128}$")

    def test_unpinnable_installers_are_not_offered(self):
        for inst in (ic.Vllm(), ic.Dsh(), ic.Strata()):
            self.assertFalse(inst.can_install, inst.key)
            with mock.patch.object(netfetch, "fetch", side_effect=AssertionError("no network")), \
                    self.assertRaises(RuntimeError):
                inst.latest(ic.Gpu("nvidia"))

    def test_install_without_digest_downloads_and_runs_nothing(self):
        release = ic.Release("v1.0.0", [("Jan_1.0.0_amd64.AppImage", "https://github.com/j", 5)])
        with mock.patch.object(ic, "download") as download, mock.patch.object(ic.ai_core, "read_bounded_output") as run, \
                self.assertRaises(RuntimeError):
            ic.Jan().install(self.home / "jan", self.home / "data", False, False, ic.Gpu(), release,
                             lambda *a: None, lambda: False)
        download.assert_not_called()
        run.assert_not_called()

    def test_agy_takes_only_the_pinned_tarball(self):
        import release_pins
        with mock.patch.object(netfetch, "fetch", side_effect=AssertionError("no network")), \
                mock.patch.object(ic.os, "uname", return_value=mock.Mock(machine="x86_64")):
            release = ic.Agy().latest(ic.Gpu())
        url, digest = release_pins.AGY[1]["amd64"]
        self.assertEqual(release.version, "v" + release_pins.AGY[0])
        self.assertEqual(release.assets, [("cli_linux_x64.tar.gz", url, 0)])
        self.assertEqual(release.digests, {"cli_linux_x64.tar.gz": digest.split(":", 1)[1]})
        with mock.patch.object(ic.os, "uname", return_value=mock.Mock(machine="riscv64")), self.assertRaises(RuntimeError):
            ic.Agy().latest(ic.Gpu())

    def test_lm_studio_and_bionic_are_not_installed_from_here(self):
        for inst in (ic.LmStudio(), ic.Bionic()):
            self.assertFalse(inst.can_install)
            with self.assertRaises(NotImplementedError):
                inst.latest(ic.Gpu())
            release = ic.Release("v1", [("a.AppImage", "https://installers.lmstudio.ai/a", 5)], {"a.AppImage": self.digest})
            with mock.patch.object(ic, "download") as download, self.assertRaises(RuntimeError):
                inst.install(self.home / inst.key, self.home / "m", False, False, ic.Gpu(), release,
                             lambda *a: None, lambda: False)
            download.assert_not_called()
