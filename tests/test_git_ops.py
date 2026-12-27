import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("git_ops", ROOT / "relay" / "git_ops.py")
git_ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(git_ops)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


class GitOpsTests(unittest.TestCase):
    def setUp(self):
        git_ops._file_list_cache.clear()

    def test_status_diff_and_file_list_in_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("line1\nline2\n", encoding="utf-8")
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            # Modify tracked file, stage another, add untracked text + binary
            (repo / "src" / "app.py").write_text("line1\nline2-edited\nline3\n", encoding="utf-8")
            (repo / "README.md").write_text("# Demo Updated\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            (repo / "notes.txt").write_text("hello world\n", encoding="utf-8")
            (repo / "blob.bin").write_bytes(b"\x00\x01\x02binary")

            st = git_ops.git_status(str(repo))
            self.assertTrue(st["is_repo"])
            self.assertEqual(st["branch"], "main")
            by_path = {f["path"]: f for f in st["files"]}
            self.assertIn("src/app.py", by_path)
            self.assertEqual(by_path["src/app.py"]["additions"], 2)
            self.assertEqual(by_path["src/app.py"]["deletions"], 1)
            self.assertTrue(by_path["README.md"]["staged"])
            self.assertEqual(by_path["notes.txt"]["status"], "?")

            d_mod = git_ops.git_diff(str(repo), "src/app.py", staged=False)
            self.assertIn("+line2-edited", d_mod["diff"])
            self.assertFalse(d_mod["truncated"])

            d_staged = git_ops.git_diff(str(repo), "README.md", staged=True)
            self.assertIn("+# Demo Updated", d_staged["diff"])

            d_untracked = git_ops.git_diff(str(repo), "notes.txt", staged=False)
            self.assertIn("+hello world", d_untracked["diff"])

            d_bin = git_ops.git_diff(str(repo), "blob.bin", staged=False)
            self.assertIn("Binary file", d_bin["diff"])

            files = git_ops.list_workspace_files(str(repo), "app")
            self.assertEqual(files[0], "src/app.py")

            # Clipping guard
            clipped = git_ops.git_diff(str(repo), "src/app.py", max_bytes=24)
            self.assertTrue(clipped["truncated"])

    def test_rejects_traversal_and_symlink_escape(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            outside = root / "secret.txt"
            outside.write_text("TOP SECRET\n", encoding="utf-8")
            repo = root / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "escape.txt").symlink_to(outside)

            for bad in ("../secret.txt", "/etc/passwd", "-p", "a\x00b", ""):
                res = git_ops.git_diff(str(repo), bad)
                self.assertEqual(res["diff"], "")
                self.assertTrue(res["error"])

            sym_res = git_ops.git_diff(str(repo), "escape.txt")
            self.assertEqual(sym_res["diff"], "")
            self.assertIn("outside", sym_res["error"])

    def test_non_git_directory_handles_status_and_file_walk(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain"
            plain.mkdir()
            (plain / "alpha.py").write_text("x = 1\n", encoding="utf-8")
            (plain / "nested").mkdir()
            (plain / "nested" / "beta.md").write_text("hi\n", encoding="utf-8")

            st = git_ops.git_status(str(plain))
            self.assertFalse(st["is_repo"])
            self.assertEqual(st["files"], [])

            files = git_ops.list_workspace_files(str(plain), "beta")
            self.assertEqual(files, ["nested/beta.md"])


if __name__ == "__main__":
    unittest.main()
