import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dc = load_module("disk_cleanup", "disk_cleanup.py")
ld = load_module("install_launchd", "install_launchd.py")


def git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def make_repo_with_worktree(base: Path, wt_path: Path, branch: str = "feat/demo"):
    origin = base / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], capture_output=True, check=True)
    primary = base / "repo"
    subprocess.run(["git", "clone", str(origin), str(primary)], capture_output=True, check=True)
    git(primary, "config", "user.name", "Test User")
    git(primary, "config", "user.email", "test@example.com")
    (primary / ".gitignore").write_text("node_modules/\n.env\n*.xcresult/\n", encoding="utf-8")
    (primary / "README.md").write_text("hello\n", encoding="utf-8")
    git(primary, "add", ".gitignore", "README.md")
    git(primary, "commit", "-m", "initial")
    git(primary, "push", "-u", "origin", "main")

    wt_path.parent.mkdir(parents=True, exist_ok=True)
    git(primary, "worktree", "add", "-b", branch, str(wt_path), "origin/main")
    return origin, primary, wt_path


def create_t3_db(db_path: Path, wal: bool = False) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, "
        "updated_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT)"
    )
    con.execute(
        "CREATE TABLE orchestration_v2_projection_runs ("
        "run_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT)"
    )
    con.execute(
        "CREATE TABLE scheduled_tasks ("
        "task_id TEXT PRIMARY KEY, title TEXT, enabled INTEGER, schedule_json TEXT, "
        "workspace_strategy_json TEXT, next_run_at TEXT, run_count INTEGER)"
    )
    con.commit()
    return con


def create_codex_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TABLE threads ("
        "id TEXT PRIMARY KEY, cwd TEXT, updated_at INTEGER, archived INTEGER, "
        "is_pinned INTEGER, name TEXT, title TEXT)"
    )
    con.execute(
        "CREATE TABLE thread_attachments ("
        "id TEXT PRIMARY KEY, thread_id TEXT, attachment_type TEXT, "
        "identity_key TEXT, payload TEXT)"
    )
    con.commit()
    return con


class DiskCleanupRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.cfg_dir = self.home / ".config/disk-cleanup"
        self.cfg_dir.mkdir(parents=True)
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self.addCleanup(self._restore_home)

    def _restore_home(self):
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home

    def write_config(self, overrides=None) -> Path:
        cfg = {
            "version": 1,
            "host": socket.gethostname(),
            "volume": str(self.root),
            "projectsRoot": str(self.root / "projects"),
            "recordPath": str(self.cfg_dir / "runs.jsonl"),
            "alertStatePath": str(self.cfg_dir / "alert-state.json"),
            "auditsDir": str(self.cfg_dir / "audits"),
            "recoveryRoot": str(self.cfg_dir / "recovery"),
            "protectedPaths": [],
            "protectedPathSubstrings": ["protected-media"],
            "t3": {
                "enabled": True,
                "worktreesRoot": str(self.home / ".t3/worktrees"),
                "recoveryRoot": str(self.home / ".t3/worktree-recovery"),
                "dbPath": str(self.home / ".t3/userdata/statev2.sqlite"),
                "saveSettledWork": True,
                "allowGhPrLookup": False,
            },
            "codex": {
                "enabled": True,
                "worktreesRoots": [str(self.home / ".codex/worktrees")],
                "recoveryRoot": str(self.home / ".codex/worktree-recovery"),
                "dbPath": str(self.home / ".codex/state_5.sqlite"),
                "saveSettledWork": True,
            },
            "pnpm": {"prune": False, "storePath": str(self.home / "Library/pnpm/store")},
            "agentCacheFolders": {"enabled": False},
            "caches": {},
            "notifications": {"t3": {"enabled": False}},
        }
        if overrides:
            cfg.update(overrides)
        path = self.cfg_dir / "config.json"
        path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return path

    def test_process_failure_metadata_never_contains_command_output(self):
        for result, reason, details in [
            (PermissionError(13, "private"), "os_error", {"errno": 13}),
            (UnicodeDecodeError("utf8", b"private", 0, 1, "private"), "decode_error", {}),
            (subprocess.CompletedProcess([], -9, "private", "private"), "signal", {"signal": 9}),
            (subprocess.CompletedProcess([], 124, "private", "private"), "exit", {"exit_code": 124}),
            (subprocess.CompletedProcess([], 0, "  ", "private"), "empty_output", {}),
        ]:
            with self.subTest(reason=reason), mock.patch.object(subprocess, "run", side_effect=[result]):
                failures = []
                self.assertEqual(dc.get_running_processes(failures), (False, []))
                self.assertEqual(len(failures), 1)
                self.assertEqual(failures[0]["reason"], reason)
                self.assertTrue(details.items() <= failures[0].items())
                self.assertNotIn("private", json.dumps(failures))

    def test_process_timeout_disables_apply_and_records_private_diagnostics(self):
        sub = self.home / "Library/Caches/demo"
        sub.mkdir(parents=True)
        target = sub / "old"
        target.write_text("fixture")
        old = time.time() - 10 * 86400
        os.utime(target, (old, old))
        cfg = self.write_config({
            "t3": {"enabled": False}, "codex": {"enabled": False},
            "caches": {"safeSubdirs": [str(sub)]},
        })
        real_run = subprocess.run

        def timeout_ps(argv, **kwargs):
            if argv[0] == "ps":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=b"private-args", stderr=b"private-error")
            return real_run(argv, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=timeout_ps):
            result = dc.execute_run(cfg, apply=True, notify=False)
        self.assertTrue(target.exists())
        self.assertEqual(result["removed"], [])
        self.assertEqual(result["blockers"], ["failed to enumerate running processes"])
        log = (self.cfg_dir / "runs.jsonl").read_text()
        self.assertNotIn("private-args", log)
        self.assertNotIn("private-error", log)
        failure, = json.loads(log.splitlines()[-1])["process_check_failures"]
        self.assertEqual(failure["reason"], "timeout")
        self.assertEqual(failure["stage"], "initial")
        self.assertEqual(failure["timeout_seconds"], 15)
        self.assertGreaterEqual(failure["elapsed_ms"], 0)
        self.assertTrue(failure["at"])

        recovered = dc.execute_run(cfg, apply=True, notify=False)
        self.assertNotIn("process_check_failures", recovered)
        self.assertFalse(target.exists())

    def test_hostname_mismatch_blocks_all_mutations_and_dedupes_alert(self):
        wt = self.home / ".t3/worktrees/demo/t3-1"
        make_repo_with_worktree(self.root / "git", wt)
        con = create_t3_db(self.home / ".t3/userdata/statev2.sqlite")
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t1", "p1", "Demo", "2026-01-01T00:00:00Z", None, None,
             json.dumps({"worktreePath": str(wt), "settledOverride": "settled", "unsettledAt": None})),
        )
        con.commit()
        con.close()

        cfg_path = self.write_config({"host": "wrong-host.local"})
        with mock.patch.object(dc, "notify_t3_thread", return_value=(True, "sent")) as m_notify:
            r1 = dc.execute_run(cfg_path, apply=True, notify=True)
            r2 = dc.execute_run(cfg_path, apply=True, notify=True)

        self.assertTrue(wt.exists())
        self.assertEqual(r1["removed"], [])
        self.assertTrue(any("hostname mismatch" in b for b in r1["blockers"]))
        self.assertTrue(r1["notified"])
        self.assertFalse(r2["notified"])
        self.assertEqual(m_notify.call_count, 1)

    def test_overlap_lock_skips_concurrent_run(self):
        cfg_path = self.write_config()
        lock_path = cfg_path.parent / "disk-cleanup.lock"
        with lock_path.open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                res = dc.execute_run(cfg_path, apply=True, notify=False)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        self.assertEqual(res["event"], "skipped")
        self.assertEqual(res["reason"], "overlap_lock_held")

    def test_sqlite_wal_uncheckpointed_write_is_visible_and_blocks_removal(self):
        wt = self.home / ".t3/worktrees/demo/t3-wal"
        make_repo_with_worktree(self.root / "git", wt)
        db_path = self.home / ".t3/userdata/statev2.sqlite"
        con = create_t3_db(db_path, wal=True)
        # Initial settled state checkpointed into main DB
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t1", "p1", "Demo", "2026-01-01T00:00:00Z", None, None,
             json.dumps({"worktreePath": str(wt), "settledOverride": "settled", "unsettledAt": None})),
        )
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        # Hold a reader so the next update stays ONLY in the WAL file
        reader = sqlite3.connect(str(db_path))
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM orchestration_v2_projection_threads").fetchall()

        # Unsettle the thread (lives only in WAL!)
        con.execute(
            "UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = 't1'",
            (json.dumps({"worktreePath": str(wt), "settledOverride": "settled", "unsettledAt": "2026-12-10T00:00:00Z"}),),
        )
        con.commit()

        cfg_path = self.write_config()
        try:
            res = dc.execute_run(cfg_path, apply=True, notify=False)
        finally:
            reader.close()
            con.close()

        self.assertTrue(wt.exists())
        self.assertEqual(res["removed"], [])
        self.assertIn("T3 owner not settled/archived/deleted", res["retained_worktrees"][0]["blockers"])

    def test_t3_worktree_retires_with_verified_ignored_backup_and_preserves_branch(self):
        wt = self.home / ".t3/worktrees/demo/t3-clean"
        _, primary, _ = make_repo_with_worktree(self.root / "git", wt, branch="feat/keep-ref")
        (wt / "node_modules/pkg").mkdir(parents=True)
        (wt / "node_modules/pkg/index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (wt / ".env").write_text("SECRET_TOKEN=demo\n", encoding="utf-8")
        env_sha = hashlib.sha256(b"SECRET_TOKEN=demo\n").hexdigest()

        con = create_t3_db(self.home / ".t3/userdata/statev2.sqlite")
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t1", "p1", "Clean", "2026-01-01T00:00:00Z", None, None,
             json.dumps({"worktreePath": str(wt), "settledOverride": "settled", "unsettledAt": None})),
        )
        con.commit()
        con.close()

        cfg_path = self.write_config()
        # Dry run first: nothing removed
        dry = dc.execute_run(cfg_path, apply=False, notify=False)
        self.assertTrue(wt.exists())
        self.assertEqual(len(dry["eligible_preview"]), 1)

        # Apply run: removes checkout, keeps branch ref, backs up .env with sha256 receipt
        res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertFalse(wt.exists())
        self.assertEqual(len(res["removed"]), 1)
        item = res["removed"][0]
        self.assertTrue(item["branch_refs_intact"])
        self.assertEqual(item["generated_files_discarded"], 1)
        self.assertEqual(item["backup"]["files"], 1)
        receipt = json.loads((Path(item["backup"]["dir"]) / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["files"][0]["sha256"], env_sha)
        self.assertEqual((Path(item["backup"]["dir"]) / "ignored/.env").read_text(encoding="utf-8"), "SECRET_TOKEN=demo\n")
        # Original branch ref still exists in primary repo
        refs = git(primary, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
        self.assertIn("feat/keep-ref", refs)

    def test_settled_owner_dirty_work_saved_to_do_not_merge_branch_with_hooks_off(self):
        wt = self.home / ".t3/worktrees/demo/t3-dirty"
        origin, primary, _ = make_repo_with_worktree(self.root / "git", wt, branch="feat/wip")
        # Install a failing pre-commit hook to verify hooks are bypassed
        hook = primary / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\necho HOOK_RAN >&2\nexit 1\n", encoding="utf-8")
        os.chmod(hook, 0o755)

        (wt / "README.md").write_text("modified locally\n", encoding="utf-8")
        (wt / "notes.txt").write_text("untracked work\n", encoding="utf-8")

        con = create_t3_db(self.home / ".t3/userdata/statev2.sqlite")
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t1", "p1", "Dirty", "2026-01-01T00:00:00Z", None, None,
             json.dumps({"worktreePath": str(wt), "settledOverride": "settled", "unsettledAt": None})),
        )
        con.commit()
        con.close()

        cfg_path = self.write_config()
        # Dry run must NOT create the branch
        dry = dc.execute_run(cfg_path, apply=False, notify=False)
        self.assertTrue(wt.exists())
        self.assertTrue(dry["eligible_preview"][0]["needs_save_branch"])
        refs_before = git(primary, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
        self.assertFalse(any(r.startswith("do-not-merge/") for r in refs_before))

        # Apply saves work on local do-not-merge/* branch, never pushes, removes checkout
        res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertFalse(wt.exists())
        self.assertEqual(len(res["removed"]), 1)
        saved_br = res["removed"][0]["saved_branch"]
        self.assertTrue(saved_br.startswith("do-not-merge/"))
        self.assertEqual(git(primary, "show", f"{saved_br}:notes.txt"), "untracked work")
        self.assertEqual(git(primary, "show", f"{saved_br}:README.md"), "modified locally")
        # Verify never pushed to origin
        origin_refs = git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
        self.assertFalse(any(r.startswith("do-not-merge/") for r in origin_refs))

    def test_forbidden_ignored_artifact_blocks_before_creating_save_branch(self):
        wt = self.home / ".t3/worktrees/demo/t3-xcresult"
        _, primary, _ = make_repo_with_worktree(self.root / "git", wt, branch="feat/test")
        (wt / "README.md").write_text("dirty\n", encoding="utf-8")
        (wt / "run.xcresult").mkdir()
        (wt / "run.xcresult/Info.plist").write_text("plist", encoding="utf-8")

        con = create_t3_db(self.home / ".t3/userdata/statev2.sqlite")
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t1", "p1", "Test", "2026-01-01T00:00:00Z", None, None,
             json.dumps({"worktreePath": str(wt), "settledOverride": "settled", "unsettledAt": None})),
        )
        con.commit()
        con.close()

        cfg_path = self.write_config()
        res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertTrue(wt.exists())
        self.assertEqual(res["removed"], [])
        refs = git(primary, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
        self.assertFalse(any(r.startswith("do-not-merge/") for r in refs))

    def test_protected_path_substring_and_merge_in_progress_retain_worktrees(self):
        wt1 = self.home / ".t3/worktrees/protected-media-app/t3-1"
        make_repo_with_worktree(self.root / "git1", wt1)
        wt2 = self.home / ".t3/worktrees/demo/t3-merging"
        make_repo_with_worktree(self.root / "git2", wt2)
        gitdir2 = Path(git(wt2, "rev-parse", "--absolute-git-dir"))
        (gitdir2 / "MERGE_HEAD").write_text("0" * 40 + "\n", encoding="utf-8")

        con = create_t3_db(self.home / ".t3/userdata/statev2.sqlite")
        for tid, w in (("t1", wt1), ("t2", wt2)):
            con.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
                (tid, "p1", tid, "2026-01-01T00:00:00Z", None, None,
                 json.dumps({"worktreePath": str(w), "settledOverride": "settled", "unsettledAt": None})),
            )
        con.commit()
        con.close()

        cfg_path = self.write_config()
        res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertTrue(wt1.exists())
        self.assertTrue(wt2.exists())
        self.assertEqual(res["removed"], [])

    def test_codex_unarchived_dirty_retained_but_archived_dirty_saved_and_retired(self):
        wt_unarch = self.home / ".codex/worktrees/abc/unarch"
        make_repo_with_worktree(self.root / "git_u", wt_unarch, branch="codex/u")
        (wt_unarch / "README.md").write_text("unarchived wip\n", encoding="utf-8")

        wt_arch = self.home / ".codex/worktrees/def/arch"
        _, primary_a, _ = make_repo_with_worktree(self.root / "git_a", wt_arch, branch="codex/a")
        (wt_arch / "README.md").write_text("archived wip\n", encoding="utf-8")

        old_ts = int(time.time() - 5 * 86400)
        con = create_codex_db(self.home / ".codex/state_5.sqlite")
        con.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?)", ("c1", str(wt_unarch), old_ts, 0, 0, "u", "u"))
        con.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?)", ("c2", str(wt_arch), old_ts, 1, 0, "a", "a"))
        con.commit()
        con.close()

        cfg_path = self.write_config({"t3": {"enabled": False}})
        res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertTrue(wt_unarch.exists())
        self.assertFalse(wt_arch.exists())
        self.assertEqual(len(res["removed"]), 1)
        saved_br = res["removed"][0]["saved_branch"]
        self.assertEqual(git(primary_a, "show", f"{saved_br}:README.md"), "archived wip")

    def test_agent_cache_folders_backs_up_safe_notes_skips_secrets_and_removes_old_folder(self):
        cache_root = self.home / ".cache"
        old_dir = cache_root / "myproj-scratch-1"
        old_dir.mkdir(parents=True)
        (old_dir / "summary.md").write_text("# Notes\n", encoding="utf-8")
        (old_dir / "secret.txt").write_text("API_KEY=nope\n", encoding="utf-8")
        (old_dir / "blob.bin").write_bytes(b"0" * 1024)
        old_t = time.time() - 10 * 86400
        for p in [old_dir / "summary.md", old_dir / "secret.txt", old_dir / "blob.bin", old_dir]:
            os.utime(p, (old_t, old_t))

        fresh_dir = cache_root / "myproj-fresh"
        fresh_dir.mkdir(parents=True)
        (fresh_dir / "recent.txt").write_text("fresh\n", encoding="utf-8")

        cfg_path = self.write_config({
            "t3": {"enabled": False},
            "codex": {"enabled": False},
            "agentCacheFolders": {
                "enabled": True,
                "root": str(cache_root),
                "projectPrefixes": ["myproj-"],
                "excludeNames": [],
            },
        })
        res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertFalse(old_dir.exists())
        self.assertTrue(fresh_dir.exists())
        self.assertEqual(len(res["removed"]), 1)
        bdir = Path(res["removed"][0]["backup"]["dir"])
        self.assertTrue((bdir / "notes/summary.md").exists())
        self.assertFalse((bdir / "notes/secret.txt").exists())

    def test_project_registered_cache_marker_inode_and_internal_symlink_checks(self):
        dd = self.root / "projects/app/build/DerivedData"
        fw = dd / "Build/Products/Debug/Foo.framework/Versions/A"
        fw.mkdir(parents=True)
        (fw / "Foo").write_bytes(b"bin")
        # Valid internal relative symlink inside framework bundle
        (dd / "Build/Products/Debug/Foo.framework/Versions/Current").symlink_to("A")
        st = os.lstat(dd)
        (dd / ".cache-owner.json").write_text(
            json.dumps({"path": str(dd), "inode": st.st_ino}), encoding="utf-8"
        )
        old_t = time.time() - 10 * 86400
        for root_p, _, files in os.walk(dd):
            for fn in files:
                os.utime(Path(root_p) / fn, (old_t, old_t))

        # Second cache with mismatched inode (must be kept)
        dd_bad = self.root / "projects/app2/build/DerivedData"
        dd_bad.mkdir(parents=True)
        (dd_bad / ".cache-owner.json").write_text(
            json.dumps({"path": str(dd_bad), "inode": 999999999}), encoding="utf-8"
        )
        os.utime(dd_bad / ".cache-owner.json", (old_t, old_t))

        cfg_path = self.write_config({
            "t3": {"enabled": False},
            "codex": {"enabled": False},
            "caches": {"projectRegisteredMarkerNames": [".cache-owner.json"]},
        })
        real_run = subprocess.run
        checks = iter([0, 1])

        def fail_recheck(argv, **kwargs):
            if argv[0] == "ps":
                return subprocess.CompletedProcess(argv, next(checks), "idle idle", "")
            return real_run(argv, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=fail_recheck):
            blocked = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertTrue(dd.exists())
        failure, = blocked["process_check_failures"]
        self.assertEqual(failure["stage"], "project_registered_cache")
        self.assertEqual(failure["exit_code"], 1)

        with mock.patch.object(dc, "any_build_process_running", return_value=False):
            res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertFalse(dd.exists())
        self.assertTrue(dd_bad.exists())
        self.assertEqual(len(res["removed"]), 1)

    def test_safe_cache_subdirs_removes_aged_children_only(self):
        sub = self.home / "Library/Caches/Homebrew/downloads"
        sub.mkdir(parents=True)
        old_f = sub / "old.tar.gz"
        old_f.write_bytes(b"old")
        old_t = time.time() - 10 * 86400
        os.utime(old_f, (old_t, old_t))
        new_f = sub / "new.tar.gz"
        new_f.write_bytes(b"new")

        outside = self.root / "outside-cache"
        outside.mkdir()
        (outside / "old.bin").write_bytes(b"keep")
        os.utime(outside / "old.bin", (old_t, old_t))

        cfg_path = self.write_config({
            "t3": {"enabled": False},
            "codex": {"enabled": False},
            "caches": {"safeSubdirs": [str(sub), str(outside)]},
        })
        res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertTrue(sub.is_dir())
        self.assertFalse(old_f.exists())
        self.assertTrue(new_f.exists())
        self.assertTrue((outside / "old.bin").exists())
        self.assertEqual(len(res["removed"]), 1)

    def test_alert_deduplication_and_step_down(self):
        thresholds = dict(dc.DEFAULT_THRESHOLDS)
        state = {"active": {}, "notified_checkouts": {}, "last_recovery_bytes": 0, "last_scheduled_counts": {}}

        def mk_rec(free_gib: float, retained=None):
            return {
                "free_kib_after": int(free_gib * 1024 * 1024),
                "verified_reclaimed_bytes": 0,
                "removed": [],
                "retained_worktrees": retained or [],
                "inventory": {"recovery_total_bytes": 0, "orphaned_simulator_assets": [], "scheduled_worktree_tasks": []},
                "blockers": [],
                "failures": [],
            }

        # 1. Cross below 25 GiB (14 GiB -> bucket 2) -> fires
        a1, state = dc.evaluate_alerts(mk_rec(14.0), None, state, thresholds)
        self.assertEqual([a["key"] for a in a1], ["low_free"])

        # 2. Same level (13.5 GiB -> still bucket 2) -> quiet
        a2, state = dc.evaluate_alerts(mk_rec(13.5), mk_rec(14.0), state, thresholds)
        self.assertEqual(a2, [])

        # 3. Drop to critical 4.2 GiB -> fires again
        a3, state = dc.evaluate_alerts(mk_rec(4.2), mk_rec(13.5), state, thresholds)
        self.assertEqual([a["key"] for a in a3], ["low_free"])

        # 4. Recover to 30 GiB -> clears bucket, stays quiet
        a4, state = dc.evaluate_alerts(mk_rec(30.0), mk_rec(4.2), state, thresholds)
        self.assertEqual(a4, [])
        self.assertNotIn("low_free", state["active"])

        # 5. Drop from 30 GiB to 18 GiB (12 GiB drop + low_free) -> both fire!
        a5, state = dc.evaluate_alerts(mk_rec(18.0), mk_rec(30.0), state, thresholds)
        self.assertEqual(sorted(a["key"] for a in a5), ["free_drop", "low_free"])

    def test_install_launchd_builds_background_plist(self):
        plist = ld.build_plist(
            label="com.disk-cleanup.runner",
            script_path=Path("/abs/disk_cleanup.py"),
            config_path=Path("/abs/config.json"),
            interval_seconds=1800,
            apply=True,
            notify=True,
            python_bin="/usr/bin/python3",
            log_dir=Path("/abs/logs"),
            home_dir=Path("/Users/test"),
        )
        self.assertEqual(plist["StartInterval"], 1800)
        self.assertEqual(plist["ProcessType"], "Background")
        self.assertTrue(plist["LowPriorityIO"])
        self.assertIn("--apply", plist["ProgramArguments"])
        self.assertIn("--notify", plist["ProgramArguments"])
        self.assertIn("/Users/test/.t3/bin", plist["EnvironmentVariables"]["PATH"])

    def test_generated_node_modules_and_debug_dsyms_do_not_block_but_release_and_xcresult_do(self):
        # Third-party dSYM & test-results inside node_modules follow generated-dependency rule
        self.assertFalse(dc.is_forbidden_ignored("node_modules/.pnpm/pkg/SDWebImage.framework.dSYM/Contents/Info.plist"))
        self.assertFalse(dc.is_forbidden_ignored("node_modules/cytoscape/test-results/.last-run.json"))
        # Local Debug / Intermediates.noindex dSYMs inside DerivedData or ios/build are regenerable
        self.assertFalse(dc.is_forbidden_ignored("apps/mobile/ios/build/Build/Products/Debug-iphonesimulator/App.app.dSYM/Contents/Info.plist"))
        self.assertFalse(dc.is_forbidden_ignored("DerivedData/Build/Intermediates.noindex/ArchiveIntermediates/App/Release-iphoneos/App.app.dSYM/Info.plist"))
        self.assertFalse(dc.is_forbidden_ignored("build/DerivedData/Build/Products/Debug/Autoupdate.dSYM/Contents/Info.plist"))
        # Protected deliverables remain strictly forbidden
        self.assertTrue(dc.is_forbidden_ignored("DerivedData/Build/Products/Release-iphoneos/App.app.dSYM/Contents/Info.plist"))
        self.assertTrue(dc.is_forbidden_ignored("exports/App.app.dSYM/Contents/Info.plist"))
        self.assertTrue(dc.is_forbidden_ignored("DerivedData/Logs/Test/run.xcresult/Info.plist"))
        self.assertTrue(dc.is_forbidden_ignored("DerivedData/Build/App.ipa"))
        self.assertTrue(dc.is_forbidden_ignored("exports/App.xcarchive/Info.plist"))
        self.assertTrue(dc.is_forbidden_ignored("test-results/report.xml"))

    def test_dirty_count_changes_do_not_realert_large_checkout(self):
        thresholds = dict(dc.DEFAULT_THRESHOLDS)
        state = {"active": {}, "notified_checkouts": {}, "last_recovery_bytes": 0, "last_scheduled_counts": {}}

        def mk_rec(blockers):
            return {
                "free_kib_after": 35 * 1024 * 1024,
                "verified_reclaimed_bytes": 0,
                "removed": [],
                "retained_worktrees": [{
                    "path": "/Users/test/.codex/worktrees/ab12/repo",
                    "tool": "codex",
                    "size_bytes": 4 * 1024**3,
                    "blockers": blockers,
                    "owners": {"titles": ["demo"]},
                }],
                "inventory": {"recovery_total_bytes": 0, "orphaned_simulator_assets": [], "scheduled_worktree_tasks": []},
                "blockers": [],
                "failures": [],
            }

        a1, state = dc.evaluate_alerts(mk_rec(["Codex owner not stale (<3d)", "dirty/untracked (4 entries)"]), None, state, thresholds)
        self.assertEqual(len(a1), 1)
        # Entry count changing 4 -> 2 should NOT re-alert
        a2, state = dc.evaluate_alerts(mk_rec(["Codex owner not stale (<3d)", "dirty/untracked (2 entries)"]), None, state, thresholds)
        self.assertEqual(a2, [])
        # Clearing dirty completely IS a material blocker change -> alerts once
        a3, state = dc.evaluate_alerts(mk_rec(["Codex owner not stale (<3d)"]), None, state, thresholds)
        self.assertEqual(len(a3), 1)

    def test_codex_automation_worktree_roots_retired(self):
        wt = self.home / ".codex/automations/doc-pass/worktrees/repo-a"
        make_repo_with_worktree(self.root / "git_auto", wt, branch="codex/doc-pass")
        old_t = time.time() - 5 * 86400
        gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
        for mf in ("HEAD", "index", "logs/HEAD"):
            p = gitdir / mf
            if p.exists():
                os.utime(p, (old_t, old_t))
        con = create_codex_db(self.home / ".codex/state_5.sqlite")
        con.close()
        cfg_path = self.write_config({
            "t3": {"enabled": False},
            "codex": {
                "enabled": True,
                "worktreesRoots": [str(self.home / ".codex/worktrees")],
                "automationWorktreeRoots": [str(self.home / ".codex/automations/*/worktrees")],
                "recoveryRoot": str(self.home / ".codex/worktree-recovery"),
                "dbPath": str(self.home / ".codex/state_5.sqlite"),
            },
        })
        res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertFalse(wt.exists())
        self.assertEqual(len(res["removed"]), 1)

    def test_du_kib_tolerates_partial_permission_exit_code_1(self):
        with mock.patch.object(dc, "run_cmd", return_value=(1, "12345\t/some/dir\n", "du: Operation not permitted")):
            self.assertEqual(dc.du_kib(self.home), 12345)

    def test_npm_cache_clean_respects_threshold_and_active_installs(self):
        cache_dir = self.home / ".npm/_cacache"
        cache_dir.mkdir(parents=True)
        cfg = {"volume": str(self.root), "npm": {"cleanCache": True, "cachePath": str(cache_dir), "minCacheBytes": 1000}}
        with mock.patch.object(dc, "du_kib", return_value=2):
            res_busy = dc.run_npm_cache(cfg, [("npm", "npm install foo")], True, {}, 30)
            self.assertEqual(res_busy["status"], "skipped_active_install")
            res_dry = dc.run_npm_cache(cfg, [], False, {}, 30)
            self.assertEqual(res_dry["status"], "eligible_for_clean")

    def test_inventory_orphaned_simulator_assets_parses_nsurl_dict_paths(self):
        a1 = self.root / "sim/active.asset"
        a2 = self.root / "sim/orphan.asset"
        a1.mkdir(parents=True)
        a2.mkdir(parents=True)
        plist = self.root / "images.plist"
        plist.write_bytes(plistlib.dumps({
            "images": [
                {"path": {"relative": f"file://{a1}/AssetData/"}},
            ]
        }))
        orphans = dc.inventory_orphaned_simulator_assets(
            30, images_plist=plist, asset_paths=[str(a1), str(a2)]
        )
        self.assertEqual([o["path"] for o in orphans], [str(a2)])

    def test_filter_notifiable_alerts_respects_alert_keys(self):
        alerts = [
            {"key": "large_checkout:/tmp/a", "message": "big"},
            {"key": "low_free", "message": "low"},
            {"key": "failures", "message": "fail"},
        ]
        # Default (no alertKeys) returns all
        self.assertEqual(len(dc.filter_notifiable_alerts(alerts, {})), 3)
        # Allowlist filters out large_checkout
        filtered = dc.filter_notifiable_alerts(alerts, {"alertKeys": ["low_free", "failures"]})
        self.assertEqual([a["key"] for a in filtered], ["low_free", "failures"])

    def test_concurrent_unrelated_branch_creation_does_not_fail_post_removal(self):
        wt = self.home / ".t3/worktrees/demo/t3-conc"
        _, primary, _ = make_repo_with_worktree(self.root / "git_c", wt, branch="feat/target")
        con = create_t3_db(self.home / ".t3/userdata/statev2.sqlite")
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t1", "p1", "Demo", "2026-01-01T00:00:00Z", None, None,
             json.dumps({"worktreePath": str(wt), "settledOverride": "settled", "unsettledAt": None})),
        )
        con.commit()
        con.close()

        real_run = dc.run_cmd

        def side_effect_run(argv, **kwargs):
            res = real_run(argv, **kwargs)
            if "worktree" in argv and "remove" in argv and res[0] == 0:
                # Simulate another agent creating an unrelated branch concurrently
                git(primary, "branch", "feat/concurrent-other", "main")
            return res

        cfg_path = self.write_config({"codex": {"enabled": False}})
        with mock.patch.object(dc, "run_cmd", side_effect=side_effect_run):
            res = dc.execute_run(cfg_path, apply=True, notify=False)
        self.assertEqual(res["failures"], [])
        self.assertEqual(len(res["removed"]), 1)
        self.assertTrue(res["removed"][0]["branch_refs_intact"])


class CodexStateSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "state_5.sqlite"
        con = sqlite3.connect(str(self.db))
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            "CREATE TABLE threads (id TEXT, cwd TEXT, updated_at TEXT, archived INTEGER, "
            "is_pinned INTEGER, title TEXT)"
        )
        con.execute(
            "CREATE TABLE thread_attachments (thread_id TEXT, attachment_type TEXT, "
            "identity_key TEXT, payload TEXT)"
        )
        con.execute("INSERT INTO threads VALUES ('t1', '/tmp/wt', '2026-12-13T00:00:00Z', 0, 0, 'One')")
        con.execute("INSERT INTO thread_attachments VALUES ('t1', 'worktree', '/tmp/wt', '{}')")
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        # Codex's bundled SQLite deletes its sidecars on close; Apple's keeps
        # them (persistent WAL), so remove them to reproduce Codex's state.
        for suffix in ("-wal", "-shm"):
            Path(f"{self.db}{suffix}").unlink(missing_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_checkpointed_wal_db_without_sidecars_reads_through_snapshot(self):
        self.assertFalse(Path(f"{self.db}-wal").exists())
        self.assertFalse(Path(f"{self.db}-shm").exists())
        with self.assertRaises(sqlite3.OperationalError):
            sqlite3.connect(f"file:{self.db}?mode=ro", uri=True).execute("SELECT 1 FROM threads")

        state, err = dc.load_codex_state(self.db)

        self.assertIsNone(err)
        self.assertEqual(list(state["threads"]), ["t1"])
        self.assertEqual(state["attachments"][0]["identity_key"], "/tmp/wt")
        self.assertFalse(Path(f"{self.db}-shm").exists(), "must not create sidecars on the live db")

    def test_live_writer_reads_wal_directly(self):
        writer = sqlite3.connect(str(self.db))
        try:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO threads VALUES ('t2', '/tmp/wt2', '2026-12-13T00:00:00Z', 0, 0, 'Two')")
            writer.commit()
            with mock.patch.object(dc, "_query_codex_snapshot") as snap:
                state, err = dc.load_codex_state(self.db)
            snap.assert_not_called()
            self.assertIsNone(err)
            self.assertEqual(sorted(state["threads"]), ["t1", "t2"])
        finally:
            writer.close()

    def test_db_changing_during_snapshot_fails_closed(self):
        stats = iter([(1, 100), (2, 100)])
        with mock.patch.object(dc, "_snapshot_stat", side_effect=lambda _p: next(stats)):
            state, err = dc.load_codex_state(self.db)
        self.assertIsNone(state)
        self.assertEqual(err, "Codex sqlite changed during snapshot")


class CodexIntermediatesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.derived = self.home / ".codex/visualizations/2026/12/11/01a26429-f007-7a91-aae4-650c9f001f4c/test/derived"
        self.inter = self.derived / "Build/Intermediates.noindex"
        self.db = self.inter / "XCBuildData/build.db"
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"fixture")
        (self.derived / "info.plist").write_bytes(plistlib.dumps({"WorkspacePath": "/src/Test.xcodeproj"}))
        self.product = self.derived / "Build/Products/Test.app"
        self.product.mkdir(parents=True)
        self.config = {"caches": {"cleanCodexVisualizationIntermediates": True}}
        for patch in (mock.patch.object(Path, "home", return_value=self.home),
                      mock.patch.object(dc, "get_running_processes", return_value=(True, [])),
                      mock.patch.object(dc, "df_volume_kib", return_value=(100, 200)),
                      mock.patch.object(dc, "lsof_is_clean", return_value=(True, ""))):
            patch.start()
            self.addCleanup(patch.stop)
        self.age()

    def age(self):
        old = time.time() - 8 * 86400
        for p in [self.derived / "info.plist", self.inter, *self.inter.rglob("*")]:
            if not p.is_symlink():
                os.utime(p, (old, old))

    def cleanup(self, apply=True, procs=None):
        return dc.run_codex_intermediates(self.config, dc.DEFAULT_LIMITS, procs or [], apply)

    def test_opt_in_preview_and_narrow_removal(self):
        self.assertEqual(dc.run_codex_intermediates({}, dc.DEFAULT_LIMITS, [], True), [])
        (self.inter / "Digg.build/assetcatalog_output/thinned").mkdir(parents=True)
        (self.inter / "Digg.build/assetcatalog_output/thinned/AppIcon60x60.png").touch()
        self.age()
        self.assertEqual(self.cleanup(False)[0]["status"], "eligible")
        self.assertTrue(self.db.exists())
        self.assertEqual(self.cleanup()[0]["status"], "removed")
        self.assertFalse(self.inter.exists())
        self.assertTrue(self.product.exists())
        self.assertTrue((self.derived / "info.plist").exists())
        self.assertEqual(self.cleanup(), [])

    def test_week_minimum_and_recent_workspace_metadata(self):
        two_days_ago = time.time() - 2 * 86400
        os.utime(self.db, (two_days_ago, two_days_ago))
        result = dc.run_codex_intermediates(self.config, {"cacheAgeDays": 1}, [], True)
        self.assertEqual(result[0]["status"], "retained")
        self.age()
        (self.derived / "info.plist").touch()
        self.assertEqual(self.cleanup()[0]["status"], "retained")
        self.assertTrue(self.db.exists())

    def test_recent_nested_file_and_unknown_content(self):
        self.db.touch()
        self.assertEqual(self.cleanup()[0]["status"], "retained")
        for name in ("proof.png", "clip.mov", "test.xcresult", "App.dSYM", "notes.txt", ".env"):
            with self.subTest(name=name):
                file = self.inter / name
                file.touch()
                self.age()
                self.assertEqual(self.cleanup()[0]["status"], "retained")
                file.unlink()
        self.assertTrue(self.db.exists())

    def test_protected_workspace_and_nested_path(self):
        self.config["protectedPathSubstrings"] = ["test.xcodeproj"]
        self.assertEqual(self.cleanup()[0]["status"], "retained")
        self.config["protectedPathSubstrings"] = []
        self.config["protectedPaths"] = [str(self.db)]
        self.assertEqual(self.cleanup()[0]["status"], "retained")
        self.assertTrue(self.db.exists())

    def test_symlink_and_bad_metadata(self):
        (self.inter / "link.o").symlink_to(self.db)
        self.age()
        self.assertEqual(self.cleanup()[0]["status"], "retained")
        (self.inter / "link.o").unlink()
        self.age()
        (self.derived / "info.plist").write_bytes(b"<?xml bad")
        self.age()
        self.assertEqual(self.cleanup()[0]["status"], "retained")
        outside = self.home / "elsewhere"
        self.derived.rename(outside)
        self.derived.symlink_to(outside)
        self.assertEqual(self.cleanup(), [])
        self.assertTrue(self.db.exists())

    def test_busy_or_changed_during_checks(self):
        self.assertEqual(self.cleanup(procs=[("xcodebuild", "")])[0]["status"], "retained")
        dc.get_running_processes.return_value = (False, [])
        self.assertEqual(self.cleanup()[0]["status"], "retained")
        dc.get_running_processes.return_value = (True, [])
        dc.lsof_is_clean.side_effect = [(True, ""), (False, "busy")]
        self.assertEqual(self.cleanup()[0]["status"], "retained")

        def write_during_check(path):
            self.db.touch()
            return True, ""

        dc.lsof_is_clean.side_effect = write_during_check
        self.assertEqual(self.cleanup()[0]["status"], "retained")
        self.assertTrue(self.db.exists())


if __name__ == "__main__":
    unittest.main()
