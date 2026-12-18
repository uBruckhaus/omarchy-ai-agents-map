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


if __name__ == "__main__":
    unittest.main()
