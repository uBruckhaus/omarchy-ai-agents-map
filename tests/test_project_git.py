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


if __name__ == "__main__":
    unittest.main()
