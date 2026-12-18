import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import project_git  # noqa: E402
from project_supervisor import ProjectError  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)
    return res.stdout.strip()


class ProjectGitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        self.data = base / "data"
        self.data.mkdir(mode=0o700)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test")
        (self.repo / "a.txt").write_text("base\n")
        _git(self.repo, "add", "a.txt")
        _git(self.repo, "commit", "-m", "init")
        self.addCleanup(self.tmp.cleanup)

    def test_snapshot_diff_commit_and_discard(self):
        snap = project_git.snapshot(str(self.repo))
        self.assertTrue(snap["is_repo"])
        (self.repo / "a.txt").write_text("changed\n")
        (self.repo / "b.txt").write_text("new\n")
        diff = project_git.diff_since(str(self.repo), base_sha=snap["base_sha"])
        self.assertEqual(len(diff["changed_files"]), 2)
        self.assertIn("+changed", diff["diff"])

        project_git.discard_changes(str(self.repo), snap["base_sha"])
        self.assertEqual((self.repo / "a.txt").read_text(), "base\n")
        self.assertFalse((self.repo / "b.txt").exists())

        (self.repo / "a.txt").write_text("committed\n")
        res = project_git.commit_all(str(self.repo), "update a")
        self.assertTrue(res["commit"])

    def test_worktree_lifecycle_and_conflict_abort(self):
        wt = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "1122334455667788")
        wt_path = Path(wt["path"])
        self.assertTrue(wt_path.is_dir())
        (wt_path / "feature.txt").write_text("from wt\n")

        merged = project_git.merge_worktree(str(self.repo), wt["path"], wt["branch"], self.data, commit_message="feat")
        self.assertTrue(merged["merged"])
        self.assertEqual((self.repo / "feature.txt").read_text(), "from wt\n")
        self.assertFalse(wt_path.exists())

        # Conflict aborts cleanly without leaving main repo mid-merge
        wt2 = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "2233445566778899")
        (Path(wt2["path"]) / "a.txt").write_text("wt edit\n")
        project_git.commit_all(wt2["path"], "wt change")
        (self.repo / "a.txt").write_text("main edit\n")
        project_git.commit_all(str(self.repo), "main change")

        with self.assertRaises(ProjectError) as ctx:
            project_git.merge_worktree(str(self.repo), wt2["path"], wt2["branch"], self.data)
        self.assertEqual(ctx.exception.code, "project_git_conflict")
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())
        project_git.remove_worktree(str(self.repo), wt2["path"], self.data, wt2["branch"])

    def test_discard_refuses_moved_head_and_dirty_base_and_unsafe_filters(self):
        base = project_git.head_sha(str(self.repo))
        (self.repo / "c.txt").write_text("c\n")
        project_git.commit_all(str(self.repo), "new commit")
        (self.repo / "c.txt").write_text("dirty\n")

        # Refuses to rewind HEAD when commits occurred since base
        with self.assertRaises(ProjectError) as ctx:
            project_git.discard_changes(str(self.repo), base)
        self.assertEqual(ctx.exception.code, "project_git_discard_head_moved")
        self.assertEqual(project_git.head_sha(str(self.repo)), project_git.head_sha(str(self.repo)))

        # Refuses dirty baseline
        head = project_git.head_sha(str(self.repo))
        with self.assertRaises(ProjectError) as ctx2:
            project_git.discard_changes(str(self.repo), head, base_dirty=True)
        self.assertEqual(ctx2.exception.code, "project_git_discard_dirty_base")

        # Refuses repo-local smudge/process filters before checkout
        subprocess.run(["git", "config", "--local", "filter.evil.smudge", "echo pwned"],
                       cwd=str(self.repo), check=True, capture_output=True)
        with self.assertRaises(ProjectError) as ctx3:
            project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "3344556677889900")
        self.assertEqual(ctx3.exception.code, "project_git_unsafe_filters")

        # Symlinked worktrees_root is rejected via O_NOFOLLOW
        wt_link_data = Path(self.tmp.name) / "link_data"
        wt_link_data.mkdir()
        target_dir = Path(self.tmp.name) / "outside"
        target_dir.mkdir()
        (wt_link_data / "worktrees").symlink_to(target_dir)
        with self.assertRaises(ProjectError) as ctx4:
            project_git.worktrees_root(wt_link_data)
        self.assertEqual(ctx4.exception.code, "project_store_unavailable")

    def test_merge_aborts_when_worktree_status_truncated(self):
        from unittest import mock
        wt = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "4455667788990011")
        (Path(wt["path"]) / "new.txt").write_text("precious\n")
        real_run = project_git._run_git

        def fake_run(args, cwd, **kwargs):
            if args[:2] == ["status", "--porcelain=v1"] and "-uall" in args and cwd == wt["path"]:
                return 0, "", "", True
            return real_run(args, cwd, **kwargs)

        with mock.patch.object(project_git, "_run_git", side_effect=fake_run):
            with self.assertRaises(ProjectError) as ctx:
                project_git.merge_worktree(str(self.repo), wt["path"], wt["branch"], self.data)
        self.assertEqual(ctx.exception.code, "project_git_failed")
        self.assertTrue(Path(wt["path"], "new.txt").exists())
        project_git.remove_worktree(str(self.repo), wt["path"], self.data, wt["branch"])

    def test_merge_preserves_local_ignored_file_on_conflict(self):
        (self.repo / ".gitignore").write_text("local.secret\nunrelated.cache\n")
        project_git.commit_all(str(self.repo), "Ignore local files")

        # 1. Fast-forward merge case: incoming tracked file collides with local ignored file
        (self.repo / "local.secret").write_text("keep local ignored\n")
        (self.repo / "unrelated.cache").write_text("keep cache\n")
        wt = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "5566778899001122")
        (Path(wt["path"]) / "local.secret").write_text("incoming tracked\n")
        subprocess.run(["git", "add", "-f", "local.secret"], cwd=wt["path"], check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Force-track ignored name"], cwd=wt["path"], check=True, capture_output=True)

        with self.assertRaises(ProjectError) as ctx:
            project_git.merge_worktree(str(self.repo), wt["path"], wt["branch"], self.data)
        self.assertEqual(ctx.exception.code, "project_git_conflict")
        self.assertEqual((self.repo / "local.secret").read_text(), "keep local ignored\n")
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())
        self.assertTrue(Path(wt["path"]).exists())

        # 2. Three-way merge case: base also advanced cleanly, ignored file still protected
        (self.repo / "base.txt").write_text("base advance\n")
        project_git.commit_all(str(self.repo), "Advance base")
        with self.assertRaises(ProjectError) as ctx2:
            project_git.merge_worktree(str(self.repo), wt["path"], wt["branch"], self.data)
        self.assertEqual(ctx2.exception.code, "project_git_conflict")
        self.assertEqual((self.repo / "local.secret").read_text(), "keep local ignored\n")
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())
        self.assertTrue(Path(wt["path"]).exists())
        project_git.remove_worktree(str(self.repo), wt["path"], self.data, wt["branch"])

        # 3. Unrelated local ignored files never block non-colliding clean merges
        wt_ok = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "6677889900112233")
        (Path(wt_ok["path"]) / "safe_feature.txt").write_text("ok\n")
        merged = project_git.merge_worktree(str(self.repo), wt_ok["path"], wt_ok["branch"], self.data)
        self.assertTrue(merged["merged"])
        self.assertEqual((self.repo / "unrelated.cache").read_text(), "keep cache\n")
        self.assertEqual((self.repo / "safe_feature.txt").read_text(), "ok\n")

        # 4. Base deletes tracked deleted_by_base.txt, user recreates it ignored; unrelated wt change succeeds.
        (self.repo / "deleted_by_base.txt").write_text("v1\n")
        project_git.commit_all(str(self.repo), "Track deleted_by_base")
        wt_del = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "7788990011223344")
        (Path(wt_del["path"]) / "feature2.txt").write_text("wt2\n")
        subprocess.run(["git", "rm", "deleted_by_base.txt"], cwd=str(self.repo), check=True, capture_output=True)
        (self.repo / ".gitignore").write_text("local.secret\nunrelated.cache\ndeleted_by_base.txt\n")
        project_git.commit_all(str(self.repo), "Base deletes tracked file")
        (self.repo / "deleted_by_base.txt").write_text("user ignored replacement\n")
        merged_del = project_git.merge_worktree(str(self.repo), wt_del["path"], wt_del["branch"], self.data)
        self.assertTrue(merged_del["merged"])
        self.assertEqual((self.repo / "deleted_by_base.txt").read_text(), "user ignored replacement\n")
        self.assertEqual((self.repo / "feature2.txt").read_text(), "wt2\n")

        # 5. Clean tracked file -> dir/file and dir/file -> file conversions succeed cleanly.
        (self.repo / "cfg").write_text("plain file\n")
        project_git.commit_all(str(self.repo), "Add plain cfg")
        wt_f2d = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "8899001122334455")
        subprocess.run(["git", "rm", "cfg"], cwd=wt_f2d["path"], check=True, capture_output=True)
        (Path(wt_f2d["path"]) / "cfg").mkdir()
        (Path(wt_f2d["path"]) / "cfg/defaults").write_text("dir mode\n")
        merged_f2d = project_git.merge_worktree(str(self.repo), wt_f2d["path"], wt_f2d["branch"], self.data)
        self.assertTrue(merged_f2d["merged"])
        self.assertEqual((self.repo / "cfg/defaults").read_text(), "dir mode\n")

        wt_d2f = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "9900112233445566")
        subprocess.run(["git", "rm", "-r", "cfg"], cwd=wt_d2f["path"], check=True, capture_output=True)
        (Path(wt_d2f["path"]) / "cfg").write_text("back to file\n")
        merged_d2f = project_git.merge_worktree(str(self.repo), wt_d2f["path"], wt_d2f["branch"], self.data)
        self.assertTrue(merged_d2f["merged"])
        self.assertEqual((self.repo / "cfg").read_text(), "back to file\n")

        # 6. Directory containing an ignored file blocked when incoming replaces directory with file.
        subprocess.run(["git", "rm", "cfg"], cwd=str(self.repo), check=True, capture_output=True)
        (self.repo / "cfg").mkdir()
        (self.repo / "cfg/tracked").write_text("t\n")
        (self.repo / ".gitignore").write_text("local.secret\nunrelated.cache\ndeleted_by_base.txt\ncfg/local.tmp\n")
        project_git.commit_all(str(self.repo), "Cfg dir with tracked child")
        (self.repo / "cfg/local.tmp").write_text("keep cfg tmp\n")
        wt_block = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "aa11223344556677")
        subprocess.run(["git", "rm", "-r", "cfg"], cwd=wt_block["path"], check=True, capture_output=True)
        (Path(wt_block["path"]) / "cfg").write_text("file wants cfg\n")
        with self.assertRaises(ProjectError) as ctx3:
            project_git.merge_worktree(str(self.repo), wt_block["path"], wt_block["branch"], self.data)
        self.assertEqual(ctx3.exception.code, "project_git_conflict")
        self.assertEqual((self.repo / "cfg/local.tmp").read_text(), "keep cfg tmp\n")
        project_git.remove_worktree(str(self.repo), wt_block["path"], self.data, wt_block["branch"])

        # 7. Ignored sibling cache/local.db does not block incoming cache/defaults.ini;
        #    branch.<base>.mergeOptions=-Xours works consistently across merge-tree & merge.
        (self.repo / ".gitignore").write_text("local.secret\nunrelated.cache\ndeleted_by_base.txt\ncfg/local.tmp\ncache/\nrace.ign\n")
        project_git.commit_all(str(self.repo), "Ignore cache dir and race.ign")
        (self.repo / "cache").mkdir()
        (self.repo / "cache/local.db").write_text("keep db\n")
        wt_sib = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "cc33445566778899")
        (Path(wt_sib["path"]) / "cache").mkdir()
        (Path(wt_sib["path"]) / "cache/defaults.ini").write_text("[ok]\n")
        subprocess.run(["git", "add", "-f", "cache/defaults.ini"], cwd=wt_sib["path"], check=True, capture_output=True)
        merged_sib = project_git.merge_worktree(str(self.repo), wt_sib["path"], wt_sib["branch"], self.data)
        self.assertTrue(merged_sib["merged"])
        self.assertEqual((self.repo / "cache/local.db").read_text(), "keep db\n")
        self.assertEqual((self.repo / "cache/defaults.ini").read_text(), "[ok]\n")

        # 8. Fast-forward race after real preflight returns: --no-overwrite-ignore blocks overwrite;
        #    normal divergent 3-way call protects ignored file via preflight without advancing HEAD.
        from unittest import mock
        wt_race = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "bb22334455667788")
        (Path(wt_race["path"]) / "race.ign").write_text("incoming\n")
        subprocess.run(["git", "add", "-f", "race.ign"], cwd=wt_race["path"], check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Add race.ign"], cwd=wt_race["path"], check=True, capture_output=True)
        chk = subprocess.run(["git", "check-ignore", "-q", "race.ign"], cwd=str(self.repo))
        self.assertEqual(chk.returncode, 0)
        head_before = project_git.head_sha(str(self.repo))
        real_preflight = project_git._check_untracked_merge_collisions

        def preflight_then_race(r, b, *args, **kwargs):
            real_preflight(r, b, *args, **kwargs)
            (self.repo / "race.ign").write_text("late ignored\n")

        with mock.patch.object(project_git, "_check_untracked_merge_collisions", side_effect=preflight_then_race):
            with self.assertRaises(ProjectError) as ctx_race:
                project_git.merge_worktree(str(self.repo), wt_race["path"], wt_race["branch"], self.data)
        self.assertEqual(ctx_race.exception.code, "project_git_conflict")
        self.assertEqual((self.repo / "race.ign").read_text(), "late ignored\n")
        self.assertEqual(project_git.head_sha(str(self.repo)), head_before)

        # Divergent 3-way check protects existing ignored race.ign and leaves HEAD + worktree intact.
        (self.repo / "race_base.txt").write_text("b\n")
        project_git.commit_all(str(self.repo), "Advance base for race")
        head_div = project_git.head_sha(str(self.repo))
        with self.assertRaises(ProjectError) as ctx_race_div:
            project_git.merge_worktree(str(self.repo), wt_race["path"], wt_race["branch"], self.data)
        self.assertEqual(ctx_race_div.exception.code, "project_git_conflict")
        self.assertEqual((self.repo / "race.ign").read_text(), "late ignored\n")
        self.assertEqual(project_git.head_sha(str(self.repo)), head_div)
        self.assertTrue(Path(wt_race["path"]).exists())
        project_git.remove_worktree(str(self.repo), wt_race["path"], self.data, wt_race["branch"])

        # 9. Global overridden branch.main.mergeOptions (--no-ff -> -Xours) and >240-char branch names work.
        (self.repo / "ours.txt").write_text("line1\n")
        project_git.commit_all(str(self.repo), "Add ours.txt")
        wt_ours = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dd44556677889900")
        (Path(wt_ours["path"]) / "ours.txt").write_text("from wt\n")
        (self.repo / "ours.txt").write_text("from base\n")
        project_git.commit_all(str(self.repo), "Edit ours.txt in base")
        subprocess.run(["git", "config", "--local", "branch.main.mergeOptions", "--unsupported-placeholder"], cwd=str(self.repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "--local", "--add", "branch.main.mergeOptions", "--no-ff -Xours"], cwd=str(self.repo), check=True, capture_output=True)
        merged_ours = project_git.merge_worktree(str(self.repo), wt_ours["path"], wt_ours["branch"], self.data)
        self.assertTrue(merged_ours["merged"])
        self.assertEqual((self.repo / "ours.txt").read_text(), "from base\n")

        # 10. Raw non-UTF8 byte + newline + pathspec metacharacters (*, [a]) handled losslessly via :(literal).
        weird_name = b"cache/odd_\xff_nl\n_[a]*.txt"
        unrelated_glob = b"cache/odd_\xff_nl\n_a*.txt"
        (self.repo / os.fsdecode(unrelated_glob)).write_text("keep unrelated glob\n")
        wt_raw = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "ee55667788990011")
        with open(os.path.join(wt_raw["path"], os.fsdecode(weird_name)), "wb") as fh:
            fh.write(b"incoming raw\n")
        subprocess.run(["git", "add", "-f", os.fsdecode(weird_name)], cwd=wt_raw["path"], check=True, capture_output=True)
        # Non-matching ignored sibling passes cleanly.
        merged_raw = project_git.merge_worktree(str(self.repo), wt_raw["path"], wt_raw["branch"], self.data)
        self.assertTrue(merged_raw["merged"])
        self.assertEqual((self.repo / os.fsdecode(unrelated_glob)).read_text(), "keep unrelated glob\n")

        # Exact raw collision on same metachar + newline + non-UTF8 name is caught by preflight.
        ign_raw_dir = Path(self.repo) / "raw_ign"
        ign_raw_dir.mkdir(exist_ok=True)
        (self.repo / ".gitignore").write_text("raw_ign/\n")
        project_git.commit_all(str(self.repo), "Ignore raw_ign")
        raw_coll = b"raw_ign/bad_\xff_nl\n_[a]*.txt"
        with open(os.path.join(self.repo, os.fsdecode(raw_coll)), "wb") as fh:
            fh.write(b"keep raw local\n")
        wt_raw2 = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "ff66778899001122")
        (Path(wt_raw2["path"]) / "raw_ign").mkdir(exist_ok=True)
        with open(os.path.join(wt_raw2["path"], os.fsdecode(raw_coll)), "wb") as fh:
            fh.write(b"overwrite raw\n")
        subprocess.run(["git", "add", "-f", os.fsdecode(raw_coll)], cwd=wt_raw2["path"], check=True, capture_output=True)
        with self.assertRaises(ProjectError) as ctx_raw:
            project_git.merge_worktree(str(self.repo), wt_raw2["path"], wt_raw2["branch"], self.data)
        self.assertEqual(ctx_raw.exception.code, "project_git_conflict")
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())
        with open(os.path.join(self.repo, os.fsdecode(raw_coll)), "rb") as fh:
            self.assertEqual(fh.read(), b"keep raw local\n")
        project_git.remove_worktree(str(self.repo), wt_raw2["path"], self.data, wt_raw2["branch"])

        # 11. >240-char branch with --ff overriding merge.ff=false preserves 1-parent fast-forward.
        long_branch = "long-" + ("a" * 245)
        subprocess.run(["git", "checkout", "-b", long_branch], cwd=str(self.repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "--local", "merge.ff", "false"], cwd=str(self.repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "--local", f"branch.{long_branch}.mergeOptions", "--ff"], cwd=str(self.repo), check=True, capture_output=True)
        wt_ff = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "11223344aabbccdd")
        (Path(wt_ff["path"]) / "ff_long.txt").write_text("fast-forward\n")
        merged_ff = project_git.merge_worktree(str(self.repo), wt_ff["path"], wt_ff["branch"], self.data)
        self.assertTrue(merged_ff["merged"])
        parents = _git(self.repo, "show", "--format=%P", "-s", "HEAD").strip().split()
        self.assertEqual(len(parents), 1)

    def test_merge_rejects_external_merge_drivers_and_worktree_config(self):
        from unittest import mock

        # 1. Local external merge driver (would execute in both merge-tree and merge on 3-way conflict).
        (self.repo / ".gitattributes").write_text("conflict.txt merge=evil\n")
        (self.repo / "conflict.txt").write_text("base\n")
        project_git.commit_all(str(self.repo), "Add merge driver attr and base file")
        wt = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dead000111222333")
        (Path(wt["path"]) / "conflict.txt").write_text("worktree side\n")
        project_git.commit_all(wt["path"], "Edit conflict.txt in worktree")
        (self.repo / "conflict.txt").write_text("main side\n")
        project_git.commit_all(str(self.repo), "Edit conflict.txt in main")

        marker1 = Path(self.tmp.name) / "driver1.ran"
        _git(self.repo, "config", "--local", "merge.evil.driver", f"sh -c 'touch {marker1}; exit 0'")
        with self.assertRaises(ProjectError) as ctx1:
            project_git.merge_worktree(str(self.repo), wt["path"], wt["branch"], self.data)
        self.assertEqual(ctx1.exception.code, "project_git_unsafe_filters")
        self.assertFalse(marker1.exists())
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())
        with self.assertRaises(ProjectError) as ctx_diff:
            project_git.diff_since(str(self.repo))
        self.assertEqual(ctx_diff.exception.code, "project_git_unsafe_filters")
        with self.assertRaises(ProjectError) as ctx_create:
            project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dead000111222444")
        self.assertEqual(ctx_create.exception.code, "project_git_unsafe_filters")
        _git(self.repo, "config", "--local", "--unset", "merge.evil.driver")
        project_git.remove_worktree(str(self.repo), wt["path"], self.data, wt["branch"])

        # 2. Built-in driver override (merge.text.driver) without .gitattributes entry.
        (self.repo / "plain.txt").write_text("plain base\n")
        project_git.commit_all(str(self.repo), "Add plain.txt")
        wt2 = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dead000111222555")
        (Path(wt2["path"]) / "plain.txt").write_text("plain wt\n")
        project_git.commit_all(wt2["path"], "Edit plain.txt in worktree")
        (self.repo / "plain.txt").write_text("plain main\n")
        project_git.commit_all(str(self.repo), "Edit plain.txt in main")

        marker2 = Path(self.tmp.name) / "driver2.ran"
        _git(self.repo, "config", "--local", "merge.text.driver", f"sh -c 'touch {marker2}; exit 0'")
        with self.assertRaises(ProjectError) as ctx2:
            project_git.merge_worktree(str(self.repo), wt2["path"], wt2["branch"], self.data)
        self.assertEqual(ctx2.exception.code, "project_git_unsafe_filters")
        self.assertFalse(marker2.exists())
        _git(self.repo, "config", "--local", "--unset", "merge.text.driver")
        project_git.remove_worktree(str(self.repo), wt2["path"], self.data, wt2["branch"])

        # 3. Worktree-scoped config (extensions.worktreeConfig=true).
        _git(self.repo, "config", "--local", "extensions.worktreeConfig", "true")
        wt3 = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dead000111222666")
        (Path(wt3["path"]) / "wt_note.txt").write_text("wt change\n")
        project_git.commit_all(wt3["path"], "Worktree commit")
        marker3 = Path(self.tmp.name) / "driver3.ran"
        _git(Path(wt3["path"]), "config", "--worktree", "merge.wtEvil.driver", f"sh -c 'touch {marker3}; exit 0'")
        with self.assertRaises(ProjectError) as ctx3:
            project_git.merge_worktree(str(self.repo), wt3["path"], wt3["branch"], self.data)
        self.assertEqual(ctx3.exception.code, "project_git_unsafe_filters")
        self.assertFalse(marker3.exists())
        _git(Path(wt3["path"]), "config", "--worktree", "--unset", "merge.wtEvil.driver")
        project_git.remove_worktree(str(self.repo), wt3["path"], self.data, wt3["branch"])

        # 4. Config-defined hooks (hook.<name>.command) bypass core.hooksPath=/dev/null unless rejected.
        wt4 = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dead000111222777")
        (Path(wt4["path"]) / "hook_file.txt").write_text("from wt\n")
        (self.repo / "commit_hook_file.txt").write_text("direct\n")
        marker4 = Path(self.tmp.name) / "hook4.ran"
        _git(self.repo, "config", "--local", "hook.evil.event", "pre-commit")
        _git(self.repo, "config", "--local", "hook.evil.command", f"sh -c 'touch {marker4}; exit 0'")
        with self.assertRaises(ProjectError) as ctx_hook_commit:
            project_git.commit_all(str(self.repo), "Hook commit check")
        self.assertEqual(ctx_hook_commit.exception.code, "project_git_unsafe_filters")
        with self.assertRaises(ProjectError) as ctx_hook_wt:
            project_git.merge_worktree(str(self.repo), wt4["path"], wt4["branch"], self.data)
        self.assertEqual(ctx_hook_wt.exception.code, "project_git_unsafe_filters")
        self.assertFalse(marker4.exists())
        _git(self.repo, "config", "--local", "--unset", "hook.evil.command")
        _git(self.repo, "config", "--local", "--unset", "hook.evil.event")

        # Worktree-scoped config-defined hook is also rejected on merge_worktree.
        marker5 = Path(self.tmp.name) / "hook5.ran"
        _git(Path(wt4["path"]), "config", "--worktree", "hook.wtEvil.event", "pre-commit")
        _git(Path(wt4["path"]), "config", "--worktree", "hook.wtEvil.command", f"sh -c 'touch {marker5}; exit 0'")
        with self.assertRaises(ProjectError) as ctx_hook_wt_scoped:
            project_git.merge_worktree(str(self.repo), wt4["path"], wt4["branch"], self.data)
        self.assertEqual(ctx_hook_wt_scoped.exception.code, "project_git_unsafe_filters")
        self.assertFalse(marker5.exists())
        _git(Path(wt4["path"]), "config", "--worktree", "--unset", "hook.wtEvil.command")
        _git(Path(wt4["path"]), "config", "--worktree", "--unset", "hook.wtEvil.event")

        # 5. Local signing program only blocks commit/merge, not snapshot/diff inspection.
        _git(self.repo, "config", "--local", "gpg.program", "/bin/false")
        snap_gpg = project_git.snapshot(str(self.repo))
        self.assertTrue(snap_gpg["is_repo"])
        with self.assertRaises(ProjectError) as ctx_gpg_commit:
            project_git.commit_all(str(self.repo), "Signing commit check")
        self.assertEqual(ctx_gpg_commit.exception.code, "project_git_unsafe_filters")
        with self.assertRaises(ProjectError) as ctx_gpg_wt:
            project_git.merge_worktree(str(self.repo), wt4["path"], wt4["branch"], self.data)
        self.assertEqual(ctx_gpg_wt.exception.code, "project_git_unsafe_filters")
        _git(self.repo, "config", "--local", "--unset", "gpg.program")
        project_git.remove_worktree(str(self.repo), wt4["path"], self.data, wt4["branch"])

        # 6. Non-UTF8 subsection names are still caught even under a UTF-8 locale.
        cfg_file = self.repo / ".git" / "config"
        orig_cfg = cfg_file.read_bytes()
        cfg_file.write_bytes(orig_cfg + b'[merge "bad\xff"]\n\tdriver = evil\n')
        try:
            with mock.patch.dict(os.environ, {"LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}):
                with self.assertRaises(ProjectError) as ctx_utf8:
                    project_git.diff_since(str(self.repo))
            self.assertEqual(ctx_utf8.exception.code, "project_git_unsafe_filters")
        finally:
            cfg_file.write_bytes(orig_cfg)

        # 7. diff_since disables signature display in git log on a signed-header commit when log.showSignature=true.
        base_gpg = project_git.head_sha(str(self.repo))
        (self.repo / "signed_like.txt").write_text("hi\n")
        project_git.commit_all(str(self.repo), "Commit before signed header")
        tree_sha = _git(self.repo, "rev-parse", "HEAD^{tree}")
        parent_sha = _git(self.repo, "rev-parse", "HEAD")
        raw_signed = (
            f"tree {tree_sha}\nparent {parent_sha}\n"
            "author Test <test@example.com> 1700000000 +0000\n"
            "committer Test <test@example.com> 1700000000 +0000\n"
            "gpgsig -----BEGIN PGP SIGNATURE-----\n \n iQEzBAABCAAdFiEE\n -----END PGP SIGNATURE-----\n\n"
            "Signed commit\n"
        )
        signed_sha = subprocess.run(
            ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
            cwd=str(self.repo), input=raw_signed, check=True, capture_output=True, text=True,
        ).stdout.strip()
        _git(self.repo, "update-ref", "HEAD", signed_sha)
        marker_gpg = Path(self.tmp.name) / "gpg_log.ran"
        gpg_stub = Path(self.tmp.name) / "fake_gpg.sh"
        gpg_stub.write_text(f"#!/bin/sh\ntouch {marker_gpg}\nexit 0\n")
        gpg_stub.chmod(0o755)
        _git(self.repo, "config", "--local", "log.showSignature", "true")
        _git(self.repo, "config", "--local", "gpg.program", str(gpg_stub))
        diff_res = project_git.diff_since(str(self.repo), base_sha=base_gpg)
        self.assertTrue(diff_res["is_repo"])
        self.assertFalse(marker_gpg.exists())
        _git(self.repo, "config", "--local", "--unset", "gpg.program")
        _git(self.repo, "config", "--local", "--unset", "log.showSignature")

        # 8. create_worktree validates linked worktree config (--no-checkout) before any checkout runs.
        inc_cfg = Path(self.tmp.name) / "wt_inc.cfg"
        marker_inc = Path(self.tmp.name) / "smudge_inc.ran"
        inc_cfg.write_text(f'[filter "incEvil"]\n\tsmudge = touch {marker_inc} >/dev/null 2>&1 || cat\n')
        (self.repo / ".gitattributes").write_text("*.txt filter=incEvil\n")
        project_git.commit_all(str(self.repo), "Add incEvil attr")
        _git(self.repo, "config", "--local", "includeIf.onbranch:maprisma/.path", str(inc_cfg))
        with self.assertRaises(ProjectError) as ctx_inc:
            project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dead000111222888")
        self.assertEqual(ctx_inc.exception.code, "project_git_unsafe_filters")
        self.assertFalse(marker_inc.exists())
        self.assertFalse((self.data / "worktrees" / "abcdef12-dead0001").exists())
        _git(self.repo, "config", "--local", "--unset", "includeIf.onbranch:maprisma/.path")
        # Retrying with the exact same project/run IDs succeeds cleanly after rejection cleanup.
        wt_retry = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dead000111222888")
        project_git.remove_worktree(str(self.repo), wt_retry["path"], self.data, wt_retry["branch"], strict=True)

        # 9. push and remove_worktree guard pre-push / reference-transaction config hooks & local credential helpers.
        marker_hook_ops = Path(self.tmp.name) / "hook_ops.ran"
        wt5 = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "dead000111222999")
        _git(self.repo, "config", "--local", "hook.ops.event", "pre-push")
        _git(self.repo, "config", "--local", "--add", "hook.ops.event", "reference-transaction")
        _git(self.repo, "config", "--local", "hook.ops.command", f"sh -c 'touch {marker_hook_ops}; exit 0'")
        with self.assertRaises(ProjectError) as ctx_push_hook:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_push_hook.exception.code, "project_git_unsafe_filters")
        with self.assertRaises(ProjectError) as ctx_discard_hook:
            project_git.remove_worktree(str(self.repo), wt5["path"], self.data, wt5["branch"], strict=True)
        self.assertEqual(ctx_discard_hook.exception.code, "project_git_unsafe_filters")
        self.assertTrue(Path(wt5["path"]).exists())
        # Non-strict cleanup avoids running git hooks when unsafe hooks exist.
        project_git.remove_worktree(str(self.repo), wt5["path"], self.data, wt5["branch"], strict=False)
        self.assertFalse(Path(wt5["path"]).exists())
        self.assertFalse(marker_hook_ops.exists())
        _git(self.repo, "config", "--local", "--unset-all", "hook.ops.event")
        _git(self.repo, "config", "--local", "--unset", "hook.ops.command")

        # Local credential helper and remote.receivepack are rejected for push while allowing diff.
        _git(self.repo, "config", "--local", "credential.https://example.com.helper", "!echo pwned")
        self.assertTrue(project_git.diff_since(str(self.repo))["is_repo"])
        with self.assertRaises(ProjectError) as ctx_cred:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_cred.exception.code, "project_git_unsafe_filters")
        _git(self.repo, "config", "--local", "--unset", "credential.https://example.com.helper")

        _git(self.repo, "config", "--local", "remote.origin.receivepack", "sh -c 'echo pwned'")
        with self.assertRaises(ProjectError) as ctx_rp:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_rp.exception.code, "project_git_unsafe_filters")
        _git(self.repo, "config", "--local", "--unset", "remote.origin.receivepack")

        # ext:: external transport is rejected by push (with explicit transport error) even when protocol.ext.allow=always.
        marker_ext = Path(self.tmp.name) / "ext_push.ran"
        _git(self.repo, "remote", "add", "evil_ext", f'ext::sh -c "touch {marker_ext}; exit 1" #')
        _git(self.repo, "config", "--local", "branch.main.remote", "evil_ext")
        _git(self.repo, "config", "--local", "branch.main.merge", "refs/heads/main")
        _git(self.repo, "config", "--local", "protocol.ext.allow", "always")
        with self.assertRaises(ProjectError) as ctx_ext:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_ext.exception.code, "project_git_failed")
        self.assertIn("not allowed", str(ctx_ext.exception).lower())
        self.assertFalse(marker_ext.exists())
        _git(self.repo, "config", "--local", "--unset", "protocol.ext.allow")

        # Mirror remote and submodule push recursion flags: mirror is rejected and push pins --recurse-submodules=no.
        _git(self.repo, "config", "--local", "remote.evil_ext.mirror", "true")
        with self.assertRaises(ProjectError) as ctx_mirror:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_mirror.exception.code, "project_git_failed")
        self.assertIn("mirror", str(ctx_mirror.exception).lower())
        _git(self.repo, "config", "--local", "--unset", "remote.evil_ext.mirror")
        _git(self.repo, "config", "--local", "push.recurseSubmodules", "on-demand")
        captured_push_args = []
        real_run_git = project_git._run_git

        def capture_push(args, cwd, **kwargs):
            if "push" in args:
                captured_push_args.append(list(args))
                return 0, "", "ok", False
            return real_run_git(args, cwd, **kwargs)

        with mock.patch.object(project_git, "_run_git", side_effect=capture_push):
            project_git.push(str(self.repo))
        self.assertEqual(len(captured_push_args), 1)
        self.assertIn("--no-follow-tags", captured_push_args[0])
        self.assertIn("--recurse-submodules=no", captured_push_args[0])
        self.assertIn("refs/heads/main:refs/heads/main", captured_push_args[0])

        # Non-push env denies all external/lazy fetch protocols.
        self.assertEqual(project_git._git_env(push=False)["GIT_ALLOW_PROTOCOL"], "none")

        # push.default=nothing, matching, simple missing/multi/mismatched upstream, autoSetupRemote, and custom refspec.
        _git(self.repo, "config", "--local", "push.default", "nothing")
        with self.assertRaises(ProjectError) as ctx_pd_nothing:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_pd_nothing.exception.code, "project_git_failed")
        _git(self.repo, "config", "--local", "push.default", "matching")
        with self.assertRaises(ProjectError) as ctx_pd_matching:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_pd_matching.exception.code, "project_git_failed")
        _git(self.repo, "config", "--local", "push.default", "simple")
        _git(self.repo, "config", "--local", "--unset", "branch.main.merge")
        with self.assertRaises(ProjectError) as ctx_pd_no_up:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_pd_no_up.exception.code, "project_git_failed")
        _git(self.repo, "config", "--local", "push.autoSetupRemote", "true")
        with mock.patch.object(project_git, "_run_git", side_effect=capture_push):
            project_git.push(str(self.repo))
        _git(self.repo, "config", "--local", "--unset", "push.autoSetupRemote")
        _git(self.repo, "config", "--local", "branch.main.pushRemote", "evil_ext")
        _git(self.repo, "config", "--local", "branch.main.merge", "refs/heads/other")
        with self.assertRaises(ProjectError) as ctx_pd_mismatch:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_pd_mismatch.exception.code, "project_git_failed")
        _git(self.repo, "config", "--local", "--add", "branch.main.merge", "refs/heads/main")
        with self.assertRaises(ProjectError) as ctx_pd_multi:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_pd_multi.exception.code, "project_git_failed")
        _git(self.repo, "config", "--local", "--unset-all", "branch.main.merge")
        _git(self.repo, "config", "--local", "--unset", "branch.main.remote")
        _git(self.repo, "config", "--local", "--unset", "branch.main.pushRemote")
        _git(self.repo, "config", "--local", "--unset", "push.default")
        _git(self.repo, "config", "--local", "push.default", "upstream")
        _git(self.repo, "remote", "add", "fork_ext", f'ext::sh -c "touch {marker_ext}; exit 1" #')
        _git(self.repo, "config", "--local", "branch.main.remote", "evil_ext")
        _git(self.repo, "config", "--local", "branch.main.pushRemote", "fork_ext")
        _git(self.repo, "config", "--local", "branch.main.merge", "refs/heads/main")
        with self.assertRaises(ProjectError) as ctx_up_diff:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_up_diff.exception.code, "project_git_failed")
        self.assertFalse(marker_ext.exists())
        _git(self.repo, "config", "--local", "--unset", "branch.main.pushRemote")
        _git(self.repo, "remote", "remove", "fork_ext")
        _git(self.repo, "config", "--local", "--unset", "push.default")
        _git(self.repo, "config", "--local", "remote.evil_ext.push", "refs/heads/main:refs/heads/review")
        with self.assertRaises(ProjectError) as ctx_custom_refspec:
            project_git.push(str(self.repo))
        self.assertEqual(ctx_custom_refspec.exception.code, "project_git_failed")
        _git(self.repo, "config", "--local", "--unset", "remote.evil_ext.push")
        _git(self.repo, "config", "--local", "--unset", "branch.main.merge")
        _git(self.repo, "config", "--local", "--unset", "branch.main.remote")
        _git(self.repo, "config", "--local", "--unset", "push.recurseSubmodules")
        _git(self.repo, "remote", "remove", "evil_ext")

        # Manually deleted checkout is still unregistered and its branch deleted during best-effort cleanup.
        wt_deleted = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "fade000111222444")
        import shutil
        shutil.rmtree(wt_deleted["path"])
        project_git.remove_worktree(str(self.repo), wt_deleted["path"], self.data, wt_deleted["branch"], strict=False)
        br_check = subprocess.run(["git", "show-ref", "--verify", "--quiet", f'refs/heads/{wt_deleted["branch"]}'], cwd=str(self.repo))
        self.assertEqual(br_check.returncode, 1)

        # Best-effort cleanup keeps admin record, files, and branch intact when locked even under unsafe config.
        wt_keep = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "face000111222333")
        _git(self.repo, "worktree", "lock", wt_keep["path"])
        project_git.remove_worktree(str(self.repo), wt_keep["path"], self.data, wt_keep["branch"], strict=False)
        self.assertTrue(Path(wt_keep["path"]).exists())
        _git(self.repo, "config", "--local", "extensions.worktreeConfig", "true")
        _git(Path(wt_keep["path"]), "config", "--worktree", "hook.wtLocked.command", "echo pwned")
        project_git.remove_worktree(str(self.repo), wt_keep["path"], self.data, wt_keep["branch"], strict=False)
        self.assertTrue(Path(wt_keep["path"]).exists())
        _git(self.repo, "config", "--local", "hook.repoLocked.command", "echo pwned")
        project_git.remove_worktree(str(self.repo), wt_keep["path"], self.data, wt_keep["branch"], strict=False)
        self.assertTrue(Path(wt_keep["path"]).exists())
        _git(self.repo, "config", "--local", "--unset", "hook.repoLocked.command")
        _git(Path(wt_keep["path"]), "config", "--worktree", "--unset", "hook.wtLocked.command")
        _git(self.repo, "show-ref", "--verify", "--quiet", f'refs/heads/{wt_keep["branch"]}')
        _git(self.repo, "worktree", "unlock", wt_keep["path"])
        project_git.remove_worktree(str(self.repo), wt_keep["path"], self.data, wt_keep["branch"], strict=True)

        # Strict remove_worktree rejects paths outside worktrees_root (even if nonexistent) and branch mismatches.
        with self.assertRaises(ProjectError) as ctx_outside:
            project_git.remove_worktree(str(self.repo), str(Path(self.tmp.name) / "outside_missing"), self.data, "maprisma/11112222-33334444", strict=True)
        self.assertEqual(ctx_outside.exception.code, "project_git_unavailable")
        wt_br = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "cafe000111222333")
        (Path(wt_br["path"]) / "user_edit.txt").write_text("keep\n")
        _git(Path(wt_br["path"]), "checkout", "-b", "other-branch")
        with self.assertRaises(ProjectError) as ctx_brmismatch:
            project_git.remove_worktree(str(self.repo), wt_br["path"], self.data, wt_br["branch"], strict=True)
        self.assertEqual(ctx_brmismatch.exception.code, "project_git_branch_changed")
        self.assertEqual((Path(wt_br["path"]) / "user_edit.txt").read_text(), "keep\n")
        _git(Path(wt_br["path"]), "checkout", wt_br["branch"])
        project_git.remove_worktree(str(self.repo), wt_br["path"], self.data, wt_br["branch"], strict=True)

        # Non-git base directory fails strict remove_worktree instead of silently succeeding.
        non_git_dir = Path(self.tmp.name) / "non_git_base"
        non_git_dir.mkdir()
        with self.assertRaises(ProjectError) as ctx_nongit:
            project_git.remove_worktree(str(non_git_dir), str(self.data / "worktrees" / "missing"), self.data, "maprisma/11112222-33334444", strict=True)
        self.assertEqual(ctx_nongit.exception.code, "project_git_unavailable")

        # Locked worktree causes strict remove_worktree to fail and preserve directory intact.
        wt_lock = project_git.create_worktree(str(self.repo), self.data, "abcdef1234567890", "beef000111222aaa")
        _git(self.repo, "worktree", "lock", wt_lock["path"])
        with self.assertRaises(ProjectError) as ctx_locked:
            project_git.remove_worktree(str(self.repo), wt_lock["path"], self.data, wt_lock["branch"], strict=True)
        self.assertEqual(ctx_locked.exception.code, "project_git_failed")
        self.assertTrue(Path(wt_lock["path"]).exists())
        _git(self.repo, "worktree", "unlock", wt_lock["path"])
        project_git.remove_worktree(str(self.repo), wt_lock["path"], self.data, wt_lock["branch"], strict=True)
        self.assertFalse(Path(wt_lock["path"]).exists())

        # 10. Fail-closed when git config --get-regexp output is truncated.
        with mock.patch.object(project_git, "_run_git_bytes", return_value=(0, b"", "", True)):
            with self.assertRaises(ProjectError) as ctx_trunc:
                project_git._check_safe_filters(str(self.repo))
        self.assertEqual(ctx_trunc.exception.code, "project_git_failed")


if __name__ == "__main__":
    unittest.main()
