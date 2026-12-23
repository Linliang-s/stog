"""Integration tests: real file:// repositories, no company server or project."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from stoglib.apply import Change, execute
from stoglib.common import Error, svn

CLI = Path(__file__).resolve().parents[1] / "stog"
TEXT = "one\ntwo\nthree\nfour\nfive\nsix\nseven\n"


class Integration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = root = Path(tmp.name).resolve()
        self.env = dict(os.environ, HOME=str(root), GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@localhost",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@localhost")
        self.wc = root / "项目 wc"
        self.repo = root / "项目 wc-git"
        self.wt = root / "task"
        self.url = (root / "store").as_uri()
        self.cmd(root, "svnadmin", "create", "store")
        self.cmd(root, "svn", "co", self.url, self.wc)
        for name, content in {"hello": TEXT, "delete me": "gone\n", "pom.xml": "<a/>",
                              "config": "secret", "中文 @1": "ok", "data": "x\0y"}.items():
            (self.wc / name).write_text(content)
        self.cmd(self.wc, "svn", "add", "--force", ".")
        self.cmd(self.wc, "svn", "ci", "-m", "initial")
        (self.wc / "pom.xml").write_text("local")
        self.cmd(self.wc, "svn", "changelist", "out", "pom.xml")
        (self.wc / "AGENTS.md").write_text("local notes")
        (self.wc / "untracked").write_text("keep")
        self.rules = root / "rules.json"
        self.rules.write_text(json.dumps({"local": ["config"], "include": ["AGENTS.md"]}))

    def cmd(self, cwd, *args, fail=False):
        result = subprocess.run(args, cwd=cwd, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        self.assertEqual(result.returncode != 0, fail, f"{args}\n{result.stdout}")
        return result.stdout

    def stog(self, *args, cwd=None, fail=False):
        return self.cmd(cwd or self.wt, sys.executable, CLI, *args, fail=fail)

    def start(self):
        self.stog("init", "--config", self.rules, cwd=self.wc)
        self.cmd(self.repo, "git", "worktree", "add", "-b", "task", self.wt)

    def commit(self):
        self.cmd(self.wt, "git", "add", "-A")
        self.cmd(self.wt, "git", "commit", "-m", "task")

    def test_end_to_end(self):
        self.stog("init", "--config", self.rules, "--dry-run", cwd=self.wc)
        self.assertFalse(self.repo.exists())
        self.start()
        self.assertFalse((self.wt / "config").exists())
        self.assertFalse((self.wt / "untracked").exists())
        self.assertEqual((self.wt / "AGENTS.md").read_text(), "local notes")
        self.stog("hydrate")
        self.assertEqual((self.wt / "config").read_text(), "secret")
        (self.wt / "config").write_text("my secret")
        self.stog("hydrate")
        self.assertEqual((self.wt / "config").read_text(), "my secret")
        self.assertEqual(self.cmd(self.wt, "git", "status", "--porcelain"), "")
        (self.wt / "AGENTS.md").write_text("oops")
        (self.wt / "pom.xml").write_text("oops")
        (self.wt / "hello").write_text("edited\n")
        (self.wt / "delete me").unlink()
        (self.wt / "中文 @1").write_text("changed")
        (self.wt / "new dir").mkdir()
        (self.wt / "new dir/名字@").write_bytes(b"a\0b")
        self.commit()
        self.assertIn("+edited", self.stog("diff"))
        self.stog("apply", "task", cwd=self.repo)
        self.assertEqual((self.wc / "hello").read_text(), TEXT)
        self.stog("apply", "--yes")
        self.assertEqual((self.wc / "hello").read_text(), "edited\n")
        self.assertEqual((self.wc / "中文 @1").read_text(), "changed")
        self.assertEqual((self.wc / "new dir/名字@").read_bytes(), b"a\0b")
        self.assertEqual((self.wc / "AGENTS.md").read_text(), "local notes")
        self.assertEqual((self.wc / "pom.xml").read_text(), "local")
        self.assertEqual((self.wc / "config").read_text(), "secret")
        self.assertFalse((self.wc / "delete me").exists())
        self.assertIn("待", self.stog("diff", "main", cwd=self.repo))
        self.stog("pull", "--local", fail=True)
        self.cmd(self.wc, "svn", "commit", "-m", "manual", "hello", "delete me",
                 "中文 @1@", "new dir")
        self.stog("pull", "--local", cwd=self.wc)
        self.assertEqual((self.repo / "hello").read_text(), "edited\n")
        self.assertIn("没有变化", self.stog("pull", "--local"))
        self.assertIn("待回写 0", self.stog("diff"))
        self.assertIn("基线", self.stog("status"))

    def test_concurrent_update(self):
        self.start()
        (self.wt / "hello").write_text(TEXT.replace("one", "mine"))
        self.commit()
        other = self.home / "peer"
        self.cmd(self.home, "svn", "co", self.url, other)
        (other / "hello").write_text(TEXT.replace("seven", "peer"))
        self.cmd(other, "svn", "ci", "-m", "peer")
        self.stog("pull")
        self.assertIn("三方合并", self.stog("apply", "--yes"))
        self.assertEqual((self.wc / "hello").read_text(),
                         TEXT.replace("one", "mine").replace("seven", "peer"))
        self.assertIn("待回写 0", self.stog("apply"))

    def test_conflicts_block_entire_plan(self):
        self.start()
        (self.wt / "aaa").write_text("otherwise valid")
        (self.wt / "hello").write_text("task")
        (self.wc / "hello").write_text("concurrent")
        (self.wt / "untracked").write_text("bad")
        (self.wt / "data").write_bytes(b"z\0z")
        (self.wc / "data").write_bytes(b"b\0b")
        (self.wt / "delete me").unlink()
        (self.wc / "delete me").write_text("local")
        self.commit()
        self.assertIn("4 处冲突", self.stog("apply", "--yes", fail=True))
        self.assertFalse((self.wc / "aaa").exists())
        self.assertEqual((self.wc / "hello").read_text(), "concurrent")
        self.assertEqual((self.wc / "untracked").read_text(), "keep")

    def test_refuse_dirty_or_nested(self):
        self.stog("init", ".", "nested", cwd=self.wc, fail=True)
        (self.wc / "hello").write_text("dirty")
        self.stog("init", cwd=self.wc, fail=True)
        (self.wc / "hello").write_text(TEXT)
        self.start()
        (self.repo / "hello").write_text("dirty")
        self.stog("pull", fail=True)
        self.assertEqual((self.repo / "hello").read_text(), "dirty")

    def test_symlink_escape(self):
        self.start()
        (self.wt / "escape").mkdir()
        (self.wt / "escape/file").write_text("danger")
        self.commit()
        (self.wc / "escape").symlink_to(self.home)
        self.stog("apply", "--yes", fail=True)
        self.assertFalse((self.home / "file").exists())

    def test_rollback(self):
        def fail(root, *args):
            if args[0] == "add" and args[-1] == "./new/file":
                raise Error("simulated error")
            return svn(root, *args)
        entries = [Change("hello", TEXT.encode(), b"new", 0o644),
                   Change("delete me", b"gone\n", None, 0o644),
                   Change("new/file", None, b"added", 0o644)]
        status = svn(self.wc, "status")
        with patch("stoglib.apply.svn", side_effect=fail):
            with self.assertRaisesRegex(Error, "simulated"):
                execute(self.wc, entries)
        self.assertEqual(svn(self.wc, "status"), status)
        self.assertEqual((self.wc / "hello").read_text(), TEXT)
        self.assertFalse((self.wc / "new").exists())

    def test_read_only_rename_and_historical_guards(self):
        self.start()
        (self.wt / "AGENTS.md").rename(self.wt / "published.md")
        (self.wt / "pom.xml").write_text("task should not overwrite")
        self.commit()
        self.cmd(self.wc, "svn", "changelist", "--remove", "pom.xml")
        self.cmd(self.wc, "svn", "revert", "pom.xml")
        config = Path(self.stog("config", "--path").strip())
        config.write_text(json.dumps({"local": ["config"]}))
        self.stog("pull", "--local")
        self.assertIn("待回写 0", self.stog("apply", "--yes"))
        self.assertFalse((self.wc / "published.md").exists())
        self.assertEqual((self.wc / "pom.xml").read_text(), "<a/>")

    def test_rename_and_binary(self):
        self.start()
        (self.wt / "中文 @1").rename(self.wt / "new name.txt")
        (self.wt / "data").write_bytes(b"updated\0binary")
        self.commit()
        self.stog("apply", "--yes")
        self.assertEqual((self.wc / "new name.txt").read_text(), "ok")
        self.assertFalse((self.wc / "中文 @1").exists())
        self.assertEqual((self.wc / "data").read_bytes(), b"updated\0binary")

    def test_update_conflict_keeps_git_baseline(self):
        self.start()
        other = self.home / "peer"
        self.cmd(self.home, "svn", "co", self.url, other)
        (other / "pom.xml").write_text("peer")
        self.cmd(other, "svn", "ci", "-m", "peer")
        self.stog("pull", fail=True)
        self.assertEqual((self.repo / "pom.xml").read_text(), "local")
        self.assertIn("C ", self.cmd(self.wc, "svn", "status"))

    def test_default_and_custom_destination(self):
        self.cmd(self.wc, "svn", "revert", "pom.xml")
        repo = self.home / "elsewhere"
        self.stog("init", self.wc, repo, cwd=self.home)
        self.assertIn("基线", self.stog("-C", repo, "status", cwd=self.home))
        self.assertFalse((self.wc / ".git").exists())
        self.assertFalse((repo / ".svn").exists())
        self.assertFalse((repo / "AGENTS.md").exists())
        self.assertEqual(json.loads(self.stog("config", "--default", cwd=self.home))["include"], [])

    def test_status_and_readonly(self):
        self.start()
        self.assertIn("A 0  D 0  M 0", self.stog("status"))
        (self.wc / "hello").write_text("not committed")
        (self.wc / "new").write_text("new")
        self.cmd(self.wc, "svn", "add", "new")
        self.cmd(self.wc, "svn", "delete", "delete me")
        self.assertIn("A 1  D 1  M 1", self.stog("status"))
        (self.wt / "data").write_text("change")
        self.commit()
        (self.wc / "data").chmod(0o444)
        self.assertIn("只读", self.stog("apply", "--yes", fail=True))
        self.assertEqual((self.wc / "data").read_bytes(), b"x\0y")

    def test_excluded_files_and_dirty_task(self):
        self.start()
        (self.wt / ".env").write_text("never add")
        (self.wt / "hello").write_text("unfinished")
        self.assertIn("未提交", self.stog("apply", "--yes"))
        self.assertEqual((self.wc / "hello").read_text(), TEXT)
        self.assertNotIn(".env", self.cmd(self.wt, "git", "status", "--porcelain"))
        self.assertFalse((self.wc / ".env").exists())

    def test_auto_incremental_and_no_replay(self):
        self.start()
        (self.wt / "hello").write_text("discard this")
        (self.wt / "pom.xml").write_text("protected")
        self.commit()
        self.stog("auto", "once", "--local")
        self.assertEqual((self.wc / "hello").read_text(), TEXT)
        self.stog("auto", "once", "--local", "--branch", "task")
        self.assertEqual((self.wc / "hello").read_text(), "discard this")
        self.assertEqual((self.wc / "pom.xml").read_text(), "local")
        self.stog("auto", "once", "--local", "--branch", "task", fail=True)
        self.cmd(self.wc, "svn", "revert", "hello")
        self.assertIn("没有新提交", self.stog("auto", "once", "--local", "--branch", "task"))
        (self.wt / "other").write_text("new")
        self.commit()
        self.stog("auto", "once", "--local", "--branch", "task")
        self.assertEqual((self.wc / "hello").read_text(), TEXT)
        self.assertEqual((self.wc / "other").read_text(), "new")
        self.cmd(self.wc, "svn", "ci", "-m", "manual", "other")
        (self.wt / "other").write_text("updated")
        self.commit()
        self.stog("auto", "once", "--local", "--branch", "task")
        self.assertEqual((self.wc / "other").read_text(), "updated")
        self.assertEqual((self.repo / "other").read_text(), "new")

    def test_auto_pause_and_rewrite(self):
        self.start()
        for branch in ["main", "task~1", "missing", "HEAD"]:
            self.stog("auto", "once", "--local", "--branch", branch, fail=True)
        self.stog("auto", "start", "--interval", "0", fail=True)
        (self.wt / "hello").write_text("mine")
        self.commit()
        (self.wc / "hello").write_text("pending review")
        self.stog("auto", "once", "--local", "--branch", "task", fail=True)
        self.assertEqual((self.wc / "hello").read_text(), "pending review")
        self.cmd(self.wc, "svn", "revert", "hello")
        self.stog("auto", "once", "--local", "--branch", "task")
        self.cmd(self.wc, "svn", "revert", "hello")
        self.cmd(self.wt, "git", "reset", "--hard", "main")
        self.assertIn("历史已改写", self.stog("auto", "once", "--local", "--branch", "task", fail=True))
        self.assertEqual((self.wc / "hello").read_text(), TEXT)

    def test_auto_background(self):
        import time
        self.start()
        other = self.home / "peer"
        self.cmd(self.home, "svn", "co", self.url, other)
        (other / "hello").write_text("from peer")
        self.cmd(other, "svn", "ci", "-m", "peer")

        def wait_for(check):
            deadline = time.monotonic() + 20
            while not check():
                if time.monotonic() > deadline:
                    self.fail(self.stog("auto", "status"))
                time.sleep(0.1)

        try:
            self.stog("auto", "start", "--interval", "1", "--branch", "task")
            self.stog("auto", "start", "--local", cwd=self.repo, fail=True)
            self.stog("auto", "once", "--local", fail=True)
            wait_for(lambda: (self.repo / "hello").read_text() == "from peer")
            self.assertIn("运行中", self.stog("auto", "status"))
            (self.wt / "auto.txt").write_text("task")
            self.commit()
            wait_for(lambda: (self.wc / "auto.txt").exists())
            self.assertEqual((self.wc / "auto.txt").read_text(), "task")
            self.assertIn("A ", self.cmd(self.wc, "svn", "status", "auto.txt"))
            self.assertEqual(self.cmd(self.home, "svnlook", "youngest", "store").strip(), "2")
            self.cmd(self.wc, "svn", "ci", "-m", "reviewed", "auto.txt")
            wait_for(lambda: (self.repo / "auto.txt").exists())
            self.assertEqual((self.repo / "auto.txt").read_text(), "task")
        finally:
            self.stog("auto", "stop", cwd=self.repo)
        self.assertIn("已停止", self.stog("auto", "status"))
        self.stog("auto", "stop")

    def test_auto_conflict_and_resume(self):
        self.start()
        (self.wt / "hello").write_text("branch")
        (self.wt / "aaa").write_text("safe")
        self.commit()
        (self.wc / "hello").write_text("peer")
        self.cmd(self.wc, "svn", "ci", "-m", "peer", "hello")
        self.assertIn("冲突", self.stog("auto", "once", "--local", "--branch", "task", fail=True))
        self.assertFalse((self.wc / "aaa").exists())
        self.assertEqual((self.wc / "hello").read_text(), "peer")
        self.assertFalse((self.repo / ".git/stog/auto-cursors.json").exists())
        (self.wt / "hello").write_text("peer")
        self.commit()
        self.stog("auto", "once", "--local", "--branch", "task")
        self.assertEqual((self.wc / "aaa").read_text(), "safe")

    def test_auto_cache_and_restart(self):
        from stoglib.auto import cycle
        from stoglib.bridge import Bridge
        from types import SimpleNamespace
        self.start()
        b = Bridge(self.repo)
        args = SimpleNamespace(local=True, branch=None)
        cache = {}
        with patch.object(b, "snapshot", wraps=b.snapshot) as snapshot:
            cycle(b, args, cache)
            cycle(b, args, cache)
            self.assertEqual(snapshot.call_count, 1)
            (self.wc / "AGENTS.md").write_text("new notes")
            cycle(b, args, cache)
            self.assertEqual(snapshot.call_count, 2)
            self.assertEqual((self.repo / "AGENTS.md").read_text(), "new notes")
        (self.wt / "hello").write_text("review")
        self.commit()
        self.stog("auto", "once", "--branch", "task", "--local")
        self.cmd(self.wc, "svn", "revert", "hello")
        self.assertIn("没有新提交", self.stog("auto", "once", "--branch", "task", "--local"))
        self.assertEqual((self.wc / "hello").read_text(), TEXT)

    def test_stale_lock_and_doctor(self):
        self.start()
        sleeper = subprocess.Popen(["sleep", "30"])
        pid = sleeper.pid
        sleeper.kill()
        sleeper.wait()
        lock = self.repo / ".git/stog/lock"
        lock.write_text(str(pid))
        self.assertIn("残留锁", self.stog("doctor", fail=True))
        self.assertIn("没有变化", self.stog("pull", "--local"))
        self.assertFalse(lock.exists())
        self.assertIn("检查完成", self.stog("doctor"))

    def test_locate_from_svn_subdir_and_custom_dest(self):
        self.cmd(self.wc, "svn", "revert", "pom.xml")
        nested = self.wc / "src"
        nested.mkdir()
        repo = self.home / "elsewhere"
        self.stog("init", self.wc, repo, cwd=self.home)
        self.assertIn("基线", self.stog("status", cwd=self.wc))
        self.assertIn("基线", self.stog("status", cwd=nested))
        self.assertIn("基线", self.stog("status", cwd=repo))

    def test_init_cleans_failed_destination(self):
        from types import SimpleNamespace
        from stoglib.bridge import init
        from stoglib.common import Error
        args = SimpleNamespace(source=".", dest=None, config=self.rules,
                               list=False, dry_run=False, rules=None)
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            with patch("stoglib.bridge.Bridge.snapshot", side_effect=Error("boom")):
                with self.assertRaisesRegex(Error, "boom"):
                    init(self.wc, args)
        self.assertFalse(self.repo.exists())

    def test_worktree_template_and_secret_hint(self):
        self.cmd(self.wc, "svn", "revert", "pom.xml")
        (self.wc / "credentials.txt").write_text("BEGIN PRIVATE KEY\nnot-a-real-key\n")
        self.cmd(self.wc, "svn", "add", "credentials.txt")
        self.cmd(self.wc, "svn", "ci", "-m", "key")
        output = self.stog("init", "--config", self.rules, "--dry-run", "--list", cwd=self.wc)
        self.assertIn("可疑", output)
        self.assertIn("credentials.txt", output)
        self.cmd(self.wc, "svn", "delete", "credentials.txt")
        self.cmd(self.wc, "svn", "ci", "-m", "drop key")
        self.start()
        dest = self.home / "login"
        self.stog("worktree", "add", dest, "-b", "feature/login", cwd=self.repo)
        self.assertEqual((dest / "config").read_text(), "secret")
        self.assertIn("node_modules/", self.stog("config", "--template", "node", cwd=self.home))
        self.assertIn("target/", self.stog("config", "--template", "maven", cwd=self.home))

    def test_prune_unused_guards(self):
        self.cmd(self.wc, "svn", "revert", "pom.xml")
        self.stog("init", "--config", self.rules, cwd=self.wc)
        meta = self.repo / ".git/stog"
        first = self.cmd(self.repo, "git", "rev-parse", "refs/stog/base").strip()
        self.assertTrue((meta / f"{first}.json").exists())
        (self.wc / "hello").write_text("next\n")
        self.cmd(self.wc, "svn", "ci", "-m", "next", "hello")
        self.stog("pull", "--local", cwd=self.repo)
        second = self.cmd(self.repo, "git", "rev-parse", "refs/stog/base").strip()
        self.assertNotEqual(first, second)
        self.assertFalse((meta / f"{first}.json").exists())
        self.assertTrue((meta / f"{second}.json").exists())

    def test_auto_log_and_install_file(self):
        self.start()
        self.stog("auto", "once", "--local")
        log = self.repo / ".git/stog/auto.log"
        self.assertTrue(log.exists())
        self.assertIn("main", log.read_text())
        output = self.stog("auto", "install", "--local", "--interval", "30", cwd=self.repo)
        self.assertIn("已写入启动配置", output)
        self.stog("auto", "uninstall", cwd=self.repo)
        self.assertIn("没有已安装的启动配置", self.stog("auto", "uninstall", cwd=self.repo))
