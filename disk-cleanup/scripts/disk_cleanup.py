#!/usr/bin/env python3
"""Deterministic, safety-gated recurring disk cleanup runner.

Implements the disk-cleanup skill checklist for automated local execution
(for example via launchd), escalating to an agent thread only when an alert
threshold, blocker, or failure requires investigation or a user decision.

Standard library only (Python 3.9+). Defaults to read-only inspection unless
--apply is passed.
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import glob
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urlparse
from xml.parsers.expat import ExpatError


DEFAULT_LIMITS = {
    "backupCapBytes": 256 * 1024 * 1024,
    "freeReserveBytes": 512 * 1024 * 1024,
    "cacheAgeDays": 7,
    "codexStaleDays": 3,
    "t3IdleHours": 24,
    "simulatorUnusedDays": 60,
    "agentCacheNoteMaxBytes": 1 * 1024 * 1024,
    "duTimeoutSeconds": 180,
}

DEFAULT_THRESHOLDS = {
    "notifyReclaimedBytes": 5 * 1024 * 1024 * 1024,
    "lowFreeBytes": 25 * 1024 * 1024 * 1024,
    "criticalFreeBytes": 5 * 1024 * 1024 * 1024,
    "lowFreeStepDownBytes": 5 * 1024 * 1024 * 1024,
    "freeDropBytes": 10 * 1024 * 1024 * 1024,
    "largeCheckoutBytes": 3 * 1024 * 1024 * 1024,
    "largeCheckoutGrowthBytes": 1 * 1024 * 1024 * 1024,
    "recoveryGrowthBytes": 1 * 1024 * 1024 * 1024,
    "scheduledTaskNewWorktrees": 2,
    "maxLargeCheckoutAlerts": 3,
}

GEN_DIR_NAMES = {"node_modules", ".next", ".turbo", "__pycache__", "DerivedData", ".build"}
GEN_FILE_NAMES = {"next-env.d.ts"}
FORBID_EXTS = (".ipa", ".apk", ".xcarchive", ".dsym", ".xcresult")
FORBID_DIR_NAMES = {"test-results"}
MEDIA_EXTS = (
    ".mp4", ".mov", ".m4v", ".wav", ".aiff", ".m4a",
    ".mp3", ".flac", ".mxf", ".prores",
)
BUILD_PROC_NAMES = {"xcodebuild", "XCBBuildService", "swift-frontend", "clang", "xctest"}
SECRET_NAME_TOKENS = (
    ".env", ".pem", ".key", ".p12", ".p8", ".jks", ".keystore",
    "id_rsa", "id_ed25519", "id_ecdsa", "secret", "credential",
    "token", "password", "apikey", "api_key", "private_key",
)
GIT_IN_PROGRESS_MARKERS = (
    "MERGE_HEAD",
    "REBASE_HEAD",
    "rebase-merge",
    "rebase-apply",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
)


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def now_stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%dT%H%M%S")


def expand(path_str: str) -> Path:
    return Path(os.path.expanduser(path_str))


def parse_timestamp(val: Any) -> Optional[float]:
    """Parse epoch seconds/ms or ISO-8601 string (Python 3.9 compatible)."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        if val > 1e12:
            return float(val) / 1000.0
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            num = float(s)
            return num / 1000.0 if num > 1e12 else num
        except ValueError:
            pass
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def ensure_path_env(extra_dirs: Optional[List[str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    home = str(Path.home())
    candidates = [
        f"{home}/.local/bin",
        f"{home}/.t3/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    if extra_dirs:
        candidates = [os.path.expanduser(d) for d in extra_dirs] + candidates
    existing = env.get("PATH", "").split(":") if env.get("PATH") else []
    merged: List[str] = []
    for entry in existing + candidates:
        if entry and entry not in merged:
            merged.append(entry)
    env["PATH"] = ":".join(merged)
    return env


def run_cmd(
    argv: List[str],
    cwd: Optional[str] = None,
    timeout: int = 60,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


def df_volume_kib(volume: str) -> Tuple[Optional[int], Optional[int]]:
    """Return (available_kib, total_kib) for volume via df -k."""
    rc, out, _ = run_cmd(["df", "-k", volume], timeout=30)
    if rc == 0:
        lines = [ln for ln in out.splitlines() if ln.strip()]
        if len(lines) >= 2:
            parts = lines[1].split()
            if len(parts) >= 4:
                try:
                    return int(parts[3]), int(parts[1])
                except ValueError:
                    pass
    try:
        du = shutil.disk_usage(volume)
        return du.free // 1024, du.total // 1024
    except OSError:
        return None, None


def read_swap_usage() -> Optional[str]:
    rc, out, _ = run_cmd(["sysctl", "-n", "vm.swapusage"], timeout=15)
    return out.strip() if rc == 0 and out.strip() else None


def read_local_snapshots(volume: str) -> Optional[List[str]]:
    rc, out, _ = run_cmd(["tmutil", "listlocalsnapshots", volume], timeout=30)
    if rc != 0:
        return None
    return [ln.strip() for ln in out.splitlines() if ln.strip().startswith("com.apple.")]


def read_apfs_vm_consumed() -> Optional[str]:
    rc, out, _ = run_cmd(["diskutil", "apfs", "list"], timeout=30)
    if rc != 0:
        return None
    in_vm = False
    for line in out.splitlines():
        if "Name:" in line and "VM" in line:
            in_vm = True
        elif in_vm and "Capacity Consumed:" in line:
            return line.split("Capacity Consumed:", 1)[1].strip()
        elif in_vm and line.strip().startswith("+--"):
            in_vm = False
    return None


def du_kib(path: Path, timeout: int = 180) -> Optional[int]:
    if not path.exists() or path.is_symlink():
        return None
    rc, out, _ = run_cmd(["du", "-sk", str(path)], timeout=timeout)
    if rc not in (0, 1) or not out.strip():
        return None
    try:
        return int(out.splitlines()[-1].split()[0])
    except (ValueError, IndexError):
        return None


def lsof_is_clean(target: Path, is_dir: bool = True, timeout: int = 300) -> Tuple[bool, str]:
    """Return (True, '') only when lsof explicitly confirms no open files or cwds."""
    cmd = ["lsof", "-nP", "+D", str(target)] if is_dir else ["lsof", "-nP", "--", str(target)]
    rc, out, err = run_cmd(cmd, timeout=timeout)
    if rc == 1 and not out.strip() and not err.strip():
        return True, ""
    if rc == 0 and out.strip():
        return False, "open files or active cwd detected"
    if err.strip():
        return False, f"lsof error: {err.strip()[:160]}"
    return False, f"lsof uncertain (rc={rc})"


def get_running_processes(
    check_failures: Optional[List[Dict[str, Any]]] = None,
    stage: str = "initial",
) -> Tuple[bool, List[Tuple[str, str]]]:
    """Keep ps output private, including any partial output on failure."""
    started = time.monotonic()
    timeout = 15

    def failed(reason: str, **details: Any) -> Tuple[bool, List[Tuple[str, str]]]:
        if check_failures is not None:
            check_failures.append({
                "stage": stage,
                "at": now_iso(),
                "elapsed_ms": round((time.monotonic() - started) * 1000),
                "timeout_seconds": timeout,
                "reason": reason,
                **details,
            })
        return False, []

    # run_cmd maps timeouts and OS errors to exit codes that ps could also return.
    try:
        result = subprocess.run(
            ["ps", "-axo", "comm=,args="], capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return failed("timeout")
    except OSError as exc:
        return failed("os_error", errno=exc.errno)
    except UnicodeDecodeError:
        return failed("decode_error")
    if result.returncode < 0:
        return failed("signal", signal=-result.returncode)
    if result.returncode:
        return failed("exit", exit_code=result.returncode)
    out = result.stdout
    procs: List[Tuple[str, str]] = []
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        comm = Path(parts[0]).name
        args = parts[1] if len(parts) > 1 else parts[0]
        procs.append((comm, args))
    if not procs:
        return failed("empty_output")
    return True, procs


def any_build_process_running(procs: List[Tuple[str, str]]) -> bool:
    for comm, _ in procs:
        if comm in BUILD_PROC_NAMES or comm.endswith("XCTRunner"):
            return True
    return False


def any_pkg_install_running(procs: List[Tuple[str, str]]) -> bool:
    """Detect active package installs or store operations; ignore dlx/exec servers."""
    active_patterns = (
        re.compile(r"\bpnpm\s+(install|i|add|up|update|remove|rm|store|fetch|rebuild)\b"),
        re.compile(r"\bnpm\s+(install|i|ci|update|up|add|cache)\b"),
        re.compile(r"\byarn\s+(install|add|up|upgrade|cache)\b"),
        re.compile(r"\bbun\s+(install|i|add|update)\b"),
    )
    ignore_patterns = (
        re.compile(r"\bpnpm\s+dlx\b"),
        re.compile(r"\bnpm\s+exec\b"),
        re.compile(r"\bnpx\b"),
    )
    for _, args in procs:
        if any(p.search(args) for p in ignore_patterns):
            continue
        if any(p.search(args) for p in active_patterns):
            return True
    return False


def is_protected_path(path: Path, config: Dict[str, Any]) -> bool:
    raw = str(path)
    try:
        real = os.path.realpath(raw)
    except OSError:
        return True
    lower_raw = raw.lower()
    lower_real = real.lower()

    # Built-in hard protections: recovery roots, app state DBs, history.
    home = str(Path.home())
    builtin_protected = [
        f"{home}/.t3/userdata",
        f"{home}/.t3/worktree-recovery",
        f"{home}/.codex/worktree-recovery",
        f"{home}/.claude/projects",
        f"{home}/.claude.json",
        f"{home}/.config/disk-cleanup/recovery",
        f"{home}/Library/Metadata/CoreSpotlight",
    ]
    configured_protected = [str(expand(p)) for p in config.get("protectedPaths", [])]
    for prot in builtin_protected + configured_protected:
        prot_real = os.path.realpath(prot)
        for cand in (raw, real):
            if cand == prot or cand.startswith(prot + "/") or cand == prot_real or cand.startswith(prot_real + "/"):
                return True

    for sub in config.get("protectedPathSubstrings", []):
        token = str(sub).strip().lower()
        if token and (token in lower_raw or token in lower_real):
            return True
    return False


def write_json_private(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def append_jsonl_private(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    if not existed:
        os.chmod(path, 0o600)


def read_last_finish_record(record_path: Path) -> Optional[Dict[str, Any]]:
    if not record_path.exists():
        return None
    last: Optional[Dict[str, Any]] = None
    try:
        with record_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("event") == "finish":
                    last = rec
    except OSError:
        return None
    return last


# ---------------------------------------------------------------------------
# SQLite ownership loaders (strict mode=ro, WAL visible, never immutable=1)
# ---------------------------------------------------------------------------


def load_t3_state(db_path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Load T3 threads, active runs, and worktree scheduled tasks read-only."""
    if not db_path.exists():
        return None, None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        return None, f"cannot open T3 sqlite read-only: {exc}"
    try:
        tables = {
            r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        required = {"orchestration_v2_projection_threads", "orchestration_v2_projection_runs"}
        if not required.issubset(tables):
            return None, f"T3 sqlite missing required tables: {sorted(required - tables)}"

        t_cols = {
            r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_threads)").fetchall()
        }
        r_cols = {
            r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_runs)").fetchall()
        }
        if not {"thread_id", "updated_at", "archived_at", "deleted_at", "payload_json"}.issubset(t_cols):
            return None, "T3 threads table schema changed unexpectedly"
        if not {"thread_id", "status"}.issubset(r_cols):
            return None, "T3 runs table schema changed unexpectedly"

        running_threads = {
            r[0]
            for r in con.execute(
                "SELECT DISTINCT thread_id FROM orchestration_v2_projection_runs WHERE status = 'running'"
            ).fetchall()
        }

        threads: List[Dict[str, Any]] = []
        for tid, title, upd, arch, dele, pj in con.execute(
            "SELECT thread_id, title, updated_at, archived_at, deleted_at, payload_json "
            "FROM orchestration_v2_projection_threads"
        ).fetchall():
            payload: Dict[str, Any] = {}
            if pj:
                try:
                    payload = json.loads(pj)
                except json.JSONDecodeError:
                    payload = {}
            wp = payload.get("worktreePath")
            threads.append(
                {
                    "id": tid,
                    "title": title or payload.get("title") or "",
                    "updated_ts": parse_timestamp(upd) or parse_timestamp(payload.get("updatedAt")),
                    "archived": bool(arch or payload.get("archivedAt")),
                    "deleted": bool(dele or payload.get("deletedAt")),
                    "pinned": bool(payload.get("pinnedAt") or payload.get("pinned")),
                    "settled_override": payload.get("settledOverride"),
                    "settled_at": payload.get("settledAt"),
                    "unsettled_at": payload.get("unsettledAt"),
                    "worktree_path": wp if isinstance(wp, str) and wp else None,
                    "worktree_real": os.path.realpath(wp) if isinstance(wp, str) and wp else None,
                    "running": tid in running_threads,
                    "payload_raw": pj or "",
                }
            )

        scheduled_worktree_tasks: List[Dict[str, Any]] = []
        if "scheduled_tasks" in tables:
            s_cols = {r[1] for r in con.execute("PRAGMA table_info(scheduled_tasks)").fetchall()}
            if {"task_id", "title", "enabled", "schedule_json", "workspace_strategy_json"}.issubset(s_cols):
                for row in con.execute(
                    "SELECT task_id, title, enabled, schedule_json, workspace_strategy_json, "
                    "next_run_at, run_count FROM scheduled_tasks WHERE enabled = 1"
                ).fetchall():
                    task_id, title, _, sched_json, ws_json, next_run, run_count = row
                    try:
                        ws = json.loads(ws_json) if ws_json else {}
                    except json.JSONDecodeError:
                        ws = {}
                    if ws.get("type") == "worktree" or "worktree" in str(ws.get("type", "")).lower():
                        scheduled_worktree_tasks.append(
                            {
                                "task_id": task_id,
                                "title": title,
                                "schedule": sched_json,
                                "workspace_strategy": ws,
                                "next_run_at": next_run,
                                "run_count": run_count,
                            }
                        )

        return {
            "threads": threads,
            "running_threads": running_threads,
            "scheduled_worktree_tasks": scheduled_worktree_tasks,
        }, None
    except sqlite3.Error as exc:
        return None, f"T3 sqlite query error: {exc}"
    finally:
        con.close()


def _sqlite_sidecar_paths(db_path: Path) -> List[Path]:
    return [Path(f"{db_path}-wal"), Path(f"{db_path}-shm")]


def _snapshot_stat(db_path: Path) -> Tuple[int, int]:
    st = db_path.stat()
    return st.st_mtime_ns, st.st_size


def _query_codex_snapshot(db_path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read a private copy of a fully checkpointed WAL database.

    A read-only connection cannot create the -shm file that a WAL database
    needs, so it fails with "unable to open database file" whenever the app
    has closed the database and removed its sidecars. With no -wal file, the
    main file holds every committed change, so a copy taken while the file
    stays unchanged (same mtime and size, still no -wal) is a consistent view.
    Any change during the copy fails closed.
    """
    if any(p.exists() for p in _sqlite_sidecar_paths(db_path)):
        return None, "Codex sqlite snapshot skipped: WAL sidecars present"
    try:
        before = _snapshot_stat(db_path)
        with tempfile.TemporaryDirectory(prefix="disk-cleanup-codex-") as tmp:
            copy_path = Path(tmp) / db_path.name
            shutil.copyfile(db_path, copy_path)
            after = _snapshot_stat(db_path)
            if before != after or any(p.exists() for p in _sqlite_sidecar_paths(db_path)):
                return None, "Codex sqlite changed during snapshot"
            con = sqlite3.connect(str(copy_path), timeout=10)
            try:
                return _query_codex_state(con)
            finally:
                con.close()
    except (OSError, sqlite3.Error) as exc:
        return None, f"Codex sqlite snapshot error: {exc}"


def load_codex_state(db_path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Load Codex threads and worktree attachments read-only.

    Reads the live database with a normal read-only connection (so WAL
    contents are seen). If that cannot open because the WAL sidecars are
    gone, falls back to a verified private snapshot.
    """
    if not db_path.exists():
        return None, None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        return None, f"cannot open Codex sqlite read-only: {exc}"
    try:
        state, err = _query_codex_state(con)
    finally:
        con.close()
    if err and "unable to open database file" in err:
        return _query_codex_snapshot(db_path)
    return state, err


def _query_codex_state(con: sqlite3.Connection) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    try:
        tables = {
            r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not {"threads", "thread_attachments"}.issubset(tables):
            return None, "Codex sqlite missing threads or thread_attachments tables"

        t_cols = {r[1] for r in con.execute("PRAGMA table_info(threads)").fetchall()}
        if not {"id", "cwd", "updated_at", "archived"}.issubset(t_cols):
            return None, "Codex threads table schema changed unexpectedly"
        has_pinned = "is_pinned" in t_cols
        has_name = "name" in t_cols
        has_title = "title" in t_cols
        title_expr = "COALESCE(name, title)" if (has_name and has_title) else ("title" if has_title else "''")
        pin_expr = "is_pinned" if has_pinned else "0"

        threads: Dict[str, Dict[str, Any]] = {}
        for tid, cwd, upd, arch, pinned, title in con.execute(
            f"SELECT id, cwd, updated_at, archived, {pin_expr}, {title_expr} FROM threads"
        ).fetchall():
            cwd_str = cwd or ""
            threads[tid] = {
                "id": tid,
                "cwd": cwd_str,
                "cwd_real": os.path.realpath(cwd_str) if cwd_str else "",
                "updated_ts": parse_timestamp(upd),
                "archived": bool(arch),
                "pinned": bool(pinned),
                "title": title or "",
            }

        attachments: List[Dict[str, Any]] = []
        for tid, typ, key, payload in con.execute(
            "SELECT thread_id, attachment_type, identity_key, payload "
            "FROM thread_attachments WHERE attachment_type IN ('worktree', 'archived_worktree')"
        ).fetchall():
            key_str = key or ""
            attachments.append(
                {
                    "thread_id": tid,
                    "type": typ,
                    "identity_key": key_str,
                    "identity_real": os.path.realpath(key_str) if key_str else "",
                    "payload": payload or "",
                }
            )
        return {"threads": threads, "attachments": attachments}, None
    except sqlite3.Error as exc:
        return None, f"Codex sqlite query error: {exc}"


# ---------------------------------------------------------------------------
# Ignored-file classification and verified backup
# ---------------------------------------------------------------------------


def is_generated_ignored(rel: str) -> bool:
    parts = rel.rstrip("/").split("/")
    if any(p in GEN_DIR_NAMES for p in parts):
        return True
    if parts[-1] in GEN_FILE_NAMES:
        return True
    if parts[:2] == [".husky", "_"]:
        return True
    if "ios" in parts:
        idx = parts.index("ios")
        if len(parts) > idx + 1 and parts[idx + 1] in ("build", "Pods"):
            return True
    # Xcode build/<scheme>/... derived layouts
    if len(parts) >= 3 and parts[0] == "build" and parts[2] in (
        "Build", "Index.noindex", "Logs", "SourcePackages", "info.plist", "ModuleCache.noindex"
    ):
        return True
    return False


def is_forbidden_ignored(rel: str) -> bool:
    """Return True if an ignored path represents a protected deliverable/artifact.

    Third-party files inside node_modules follow the generated-dependency rule.
    Local Debug/Intermediates.noindex .dSYM files inside DerivedData or ios/build
    are regenerable build caches; archives, .ipa/.apk, .xcresult, test-results,
    and standalone/release .dSYM bundles remain strictly protected.
    """
    segs = rel.rstrip("/").lower().split("/")
    if "node_modules" in segs:
        return False
    always_forbid_exts = (".ipa", ".apk", ".xcarchive", ".xcresult")
    if any(seg.endswith(always_forbid_exts) for seg in segs) or any(s in FORBID_DIR_NAMES for s in segs):
        return True
    if any(seg.endswith(".dsym") for seg in segs):
        in_build_cache = (
            "deriveddata" in segs
            or ("ios" in segs and "build" in segs)
            or (len(segs) >= 3 and segs[0] == "build" and segs[2] == "build")
        )
        is_debug_or_intermediate = (
            "intermediates.noindex" in segs
            or any(seg.startswith("debug") for seg in segs)
        )
        if in_build_cache and is_debug_or_intermediate:
            return False
        return True
    return False


def plan_ignored_files(checkout: Path) -> Dict[str, Any]:
    rc, out, err = run_cmd(
        ["git", "-C", str(checkout), "ls-files", "--others", "--ignored", "--exclude-standard", "-z"],
        timeout=600,
    )
    if rc != 0:
        return {"path": str(checkout), "error": f"ls-files failed: {err.strip()[:160]}"}
    files = [f for f in out.split("\0") if f]
    res: Dict[str, Any] = {
        "path": str(checkout),
        "gen_files": 0,
        "gen_bytes": 0,
        "backup": [],
        "backup_bytes": 0,
        "symlinks": [],
        "unsafe_symlinks": [],
        "special": [],
        "forbidden": [],
        "media": [],
    }
    real_c = os.path.realpath(str(checkout))
    for rel in files:
        full = checkout / rel
        lower = rel.lower()
        if is_forbidden_ignored(rel):
            res["forbidden"].append(rel)
        try:
            st = os.lstat(full)
        except FileNotFoundError:
            continue
        except OSError as exc:
            res["special"].append(f"{rel} ({exc})")
            continue
        if is_generated_ignored(rel):
            res["gen_files"] += 1
            if stat.S_ISREG(st.st_mode):
                res["gen_bytes"] += st.st_size
            continue
        if lower.endswith(MEDIA_EXTS):
            res["media"].append(rel)
        if stat.S_ISLNK(st.st_mode):
            tgt = os.readlink(full)
            resolved = os.path.realpath(os.path.join(os.path.dirname(str(full)), tgt))
            inside = resolved == real_c or resolved.startswith(real_c + "/")
            res["symlinks"].append(rel)
            if os.path.isabs(tgt) or not inside:
                res["unsafe_symlinks"].append(rel)
        elif stat.S_ISREG(st.st_mode):
            if st.st_uid != os.getuid():
                res["special"].append(f"{rel} (uid mismatch)")
            else:
                res["backup"].append([rel, st.st_size])
                res["backup_bytes"] += st.st_size
        else:
            res["special"].append(rel)
    return res


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def backup_files_verified(
    source_root: Path,
    rel_files: List[Tuple[str, int]],
    recovery_root: Path,
    label: str,
    meta: Dict[str, Any],
    backup_cap: int,
    free_reserve: int,
    volume: str,
    subdir_name: str = "ignored",
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Copy verified regular files into a dated owner-only recovery folder with receipt."""
    total_bytes = sum(sz for _, sz in rel_files)
    if total_bytes > backup_cap:
        return None, f"backup size {total_bytes} exceeds cap {backup_cap}"
    avail_kib, _ = df_volume_kib(volume)
    if avail_kib is None or (avail_kib * 1024 - total_bytes) < free_reserve:
        return None, "insufficient free-space reserve for backup"

    recovery_root.mkdir(parents=True, exist_ok=True)
    os.chmod(recovery_root, 0o700)
    ts = now_stamp()
    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-") or "backup"
    dest = recovery_root / f"{ts}-{safe_label}"
    suffix = 2
    while dest.exists():
        dest = recovery_root / f"{ts}-{safe_label}-{suffix}"
        suffix += 1
    files_dir = dest / subdir_name
    files_dir.mkdir(parents=True, mode=0o700)

    backed_up: List[Dict[str, Any]] = []
    for rel, _ in rel_files:
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            return None, f"unsafe relative backup path: {rel}"
        src = source_root / rel_path
        if src.is_symlink():
            return None, f"symlink encountered during backup: {rel}"
        try:
            st = os.lstat(src)
        except OSError as exc:
            return None, f"stat failed during backup ({rel}): {exc}"
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None, f"unsafe file type or owner during backup: {rel}"
        dst = files_dir / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)
        os.chmod(dst, 0o600)
        h_src = sha256_file(src)
        h_dst = sha256_file(dst)
        if h_src != h_dst:
            return None, f"sha256 mismatch for {rel}"
        backed_up.append({"rel": rel, "bytes": st.st_size, "sha256": h_src})

    receipt = {
        "source": str(source_root),
        "created": now_iso(),
        "files": backed_up,
        "file_count": len(backed_up),
        "bytes": sum(f["bytes"] for f in backed_up),
        **meta,
    }
    write_json_private(dest / "receipt.json", receipt)
    for dpath, _, _ in os.walk(dest):
        os.chmod(dpath, 0o700)
    return {"dir": str(dest), "files": len(backed_up), "bytes": receipt["bytes"]}, None


# ---------------------------------------------------------------------------
# Worktree discovery, classification, settled-owner save, and retirement
# ---------------------------------------------------------------------------


def discover_checkout_dirs(roots: List[Path]) -> Tuple[List[Path], List[Dict[str, str]]]:
    """Discover checkout directories up to depth 2 under configured roots."""
    found: List[Path] = []
    non_git: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for root in roots:
        if not root.exists() or root.is_symlink() or not root.is_dir():
            continue
        for child1 in sorted(root.iterdir()):
            if child1.is_symlink() or not child1.is_dir():
                continue
            if (child1 / ".git").exists():
                key = str(child1)
                if key not in seen:
                    seen.add(key)
                    found.append(child1)
                continue
            sub_git_found = False
            for child2 in sorted(child1.iterdir()):
                if child2.is_symlink() or not child2.is_dir():
                    continue
                if (child2 / ".git").exists():
                    sub_git_found = True
                    key = str(child2)
                    if key not in seen:
                        seen.add(key)
                        found.append(child2)
            if not sub_git_found:
                # Non-empty leftover directory without .git
                try:
                    has_entries = any(child1.iterdir())
                except OSError:
                    has_entries = True
                if has_entries:
                    non_git.append({"path": str(child1), "reason": "no .git directory or file"})
    return found, non_git


def sanitize_branch_fragment(name: str) -> str:
    cleaned = name.strip()
    if cleaned.startswith("do-not-merge/"):
        cleaned = cleaned[len("do-not-merge/"):]
    cleaned = re.sub(r"[^A-Za-z0-9._/-]+", "-", cleaned)
    cleaned = re.sub(r"/+", "/", cleaned)
    cleaned = re.sub(r"\.\.+", ".", cleaned)
    cleaned = cleaned.strip("./-")
    return cleaned or "saved-work"


def pick_unique_save_branch(repo_path: Path, base_fragment: str) -> Tuple[Optional[str], Optional[str]]:
    rc, out, err = run_cmd(
        ["git", "-C", str(repo_path), "for-each-ref", "--format=%(refname:short)", "refs/heads"],
        timeout=30,
    )
    if rc != 0:
        return None, f"for-each-ref failed: {err.strip()[:120]}"
    existing = set(out.splitlines())
    base = f"do-not-merge/{sanitize_branch_fragment(base_fragment)}"
    if base not in existing:
        return base, None
    for idx in range(2, 1000):
        cand = f"{base}-{idx}"
        if cand not in existing:
            return cand, None
    return None, "unable to find unique do-not-merge branch name"


def has_embedded_git_or_submodules(checkout: Path, git_status_lines: List[str]) -> Optional[str]:
    if (checkout / ".gitmodules").exists():
        return "has .gitmodules"
    rc, out, _ = run_cmd(["git", "-C", str(checkout), "ls-files", "--stage"], timeout=60)
    if rc != 0:
        return "git ls-files --stage failed"
    for line in out.splitlines():
        if line.startswith("160000 "):
            return "has tracked submodule (160000)"
    for line in git_status_lines:
        if line.startswith("?? "):
            rel = line[3:].strip().strip('"')
            if rel.endswith("/"):
                sub = checkout / rel.rstrip("/")
                if (sub / ".git").exists():
                    return f"embedded git repository at {rel}"
    return None


def git_in_progress_op(git_dir: Path) -> Optional[str]:
    for marker in GIT_IN_PROGRESS_MARKERS:
        if (git_dir / marker).exists():
            return marker
    return None


def check_owners_for_checkout(
    checkout: Path,
    tool: str,
    t3_state: Optional[Dict[str, Any]],
    codex_state: Optional[Dict[str, Any]],
    now: float,
    limits: Dict[str, Any],
) -> Dict[str, Any]:
    """Reconcile both T3 and Codex owners for a physical checkout path."""
    raw = str(checkout)
    real = os.path.realpath(raw)
    t3_owners: List[Dict[str, Any]] = []
    codex_owners: List[Dict[str, Any]] = []

    if t3_state is not None:
        for t in t3_state["threads"]:
            wp = t["worktree_path"]
            wr = t["worktree_real"]
            matched = False
            if wp and (wp == raw or wp.startswith(raw + "/")):
                matched = True
            elif wr and (wr == real or wr.startswith(real + "/")):
                matched = True
            elif raw in t["payload_raw"] or real in t["payload_raw"]:
                matched = True
            if matched:
                t3_owners.append(t)

    if codex_state is not None:
        matched_ids: Dict[str, Set[str]] = {}
        for tid, t in codex_state["threads"].items():
            c_raw, c_real = t["cwd"], t["cwd_real"]
            if (
                c_raw == raw or c_raw.startswith(raw + "/")
                or c_real == real or c_real.startswith(real + "/")
            ):
                matched_ids.setdefault(tid, set()).add("cwd")
        for att in codex_state["attachments"]:
            k_raw, k_real = att["identity_key"], att["identity_real"]
            if (
                k_raw == raw or k_raw.startswith(raw + "/")
                or k_real == real or k_real.startswith(real + "/")
                or f'"{raw}"' in att["payload"] or f'"{real}"' in att["payload"]
            ):
                matched_ids.setdefault(att["thread_id"], set()).add(att["type"])
        for tid, how in matched_ids.items():
            t = codex_state["threads"].get(tid)
            if t is None:
                codex_owners.append({"id": tid, "missing": True, "how": sorted(how)})
            else:
                codex_owners.append({**t, "missing": False, "how": sorted(how)})

    blockers: List[str] = []
    all_owners_settled = False

    if tool == "t3":
        if codex_owners:
            blockers.append("shared with Codex thread/attachment")
        if not t3_owners:
            blockers.append("no T3 owner found (unknown ownership)")
        else:
            idle_sec = limits["t3IdleHours"] * 3600
            settled_flags: List[bool] = []
            for o in t3_owners:
                if o["pinned"]:
                    blockers.append("T3 owner pinned")
                if o["running"]:
                    blockers.append("T3 owner run active")
                is_finished = (
                    o["deleted"]
                    or o["archived"]
                    or (o["settled_override"] == "settled" and not o["unsettled_at"])
                )
                settled_flags.append(is_finished)
                if not is_finished:
                    blockers.append("T3 owner not settled/archived/deleted")
                if o["updated_ts"] is None or (now - o["updated_ts"]) < idle_sec:
                    blockers.append(f"T3 owner updated within {limits['t3IdleHours']}h")
            if settled_flags and all(settled_flags) and not blockers:
                all_owners_settled = True
    elif tool == "codex":
        if t3_owners:
            blockers.append("shared with T3 thread")
        stale_sec = limits["codexStaleDays"] * 86400
        if codex_owners:
            if any(o.get("missing") for o in codex_owners):
                blockers.append("Codex owner thread id missing from threads table")
            live = [o for o in codex_owners if not o.get("missing")]
            if any(o.get("pinned") for o in live):
                blockers.append("Codex owner pinned")
            ages = [now - o["updated_ts"] for o in live if o.get("updated_ts") is not None]
            if len(ages) != len(live) or not ages or min(ages) <= stale_sec:
                blockers.append(f"Codex owner not stale (<{limits['codexStaleDays']}d)")
            if live and all(o.get("archived") for o in live) and not blockers:
                all_owners_settled = True
        else:
            # Unowned Codex checkout: staleness evaluated via git metadata in caller.
            pass

    titles = [o.get("title") for o in (t3_owners + codex_owners) if o.get("title")]
    return {
        "t3_owner_ids": [o["id"] for o in t3_owners],
        "codex_owner_ids": [o["id"] for o in codex_owners],
        "titles": titles[:3],
        "owner_blockers": sorted(set(blockers)),
        "all_owners_settled": all_owners_settled,
    }


def check_commit_recovery(
    checkout: Path,
    head: str,
    branch: Optional[str],
    tool: str,
    allow_gh_pr: bool,
    env: Dict[str, str],
) -> Tuple[Optional[str], Optional[str]]:
    """Return (recovery_evidence, None) if HEAD is safely recoverable."""
    if branch and branch.startswith("do-not-merge/"):
        return f"local-branch:{branch}", None

    # 1. Existing remote-tracking refs (no fetch required per WORKTREES.md)
    rc, rem, _ = run_cmd(["git", "-C", str(checkout), "branch", "-r", "--contains", head], timeout=120)
    remotes = [ln.strip() for ln in rem.splitlines() if ln.strip() and " -> " not in ln]
    if rc == 0 and remotes:
        return f"remote-ref:{remotes[0]}", None

    # 2. Ancestor of origin/main
    rc_main, _, _ = run_cmd(
        ["git", "-C", str(checkout), "merge-base", "--is-ancestor", head, "origin/main"],
        timeout=60,
    )
    if rc_main == 0:
        return "ancestor:origin/main", None

    # 3. T3 squash/rebase merge checks
    if tool == "t3":
        rc_ch, ch_out, _ = run_cmd(
            ["git", "-C", str(checkout), "cherry", "origin/main", head],
            timeout=60,
        )
        if rc_ch == 0:
            lines = [ln.strip() for ln in ch_out.splitlines() if ln.strip()]
            if lines and not any(ln.startswith("+") for ln in lines):
                return "git-cherry:origin/main", None
        if allow_gh_pr:
            rc_gh, gh_out, _ = run_cmd(
                [
                    "gh", "pr", "list", "--state", "merged", "--base", "main",
                    "--search", head, "--json", "number,headRefOid",
                ],
                cwd=str(checkout),
                timeout=30,
                env=env,
            )
            if rc_gh == 0 and gh_out.strip():
                try:
                    prs = json.loads(gh_out)
                    for pr in prs:
                        if pr.get("headRefOid") == head:
                            return f"merged-pr:#{pr.get('number')}", None
                except json.JSONDecodeError:
                    pass

    return None, "HEAD not reachable from remote-tracking branch or main"


def inspect_and_retire_worktree(
    checkout: Path,
    tool: str,
    config: Dict[str, Any],
    limits: Dict[str, Any],
    t3_state: Optional[Dict[str, Any]],
    codex_state: Optional[Dict[str, Any]],
    recovery_root: Path,
    apply: bool,
    env: Dict[str, str],
) -> Dict[str, Any]:
    """Classify one checkout and, if eligible and apply=True, retire it safely."""
    now = time.time()
    size_kib = du_kib(checkout, timeout=limits["duTimeoutSeconds"])
    rec: Dict[str, Any] = {
        "path": str(checkout),
        "tool": tool,
        "size_bytes": size_kib * 1024 if size_kib is not None else None,
        "status": "retained",
        "blockers": [],
    }

    if is_protected_path(checkout, config):
        rec["blockers"].append("protected path")
        return rec

    try:
        real = os.path.realpath(str(checkout))
        st = os.lstat(checkout)
    except OSError as exc:
        rec["blockers"].append(f"stat failed: {exc}")
        return rec

    if real != str(checkout) or checkout.is_symlink():
        rec["blockers"].append("realpath mismatch / symlink")
        return rec
    if st.st_uid != os.getuid():
        rec["blockers"].append("uid mismatch")
        return rec

    git_file = checkout / ".git"
    if not git_file.is_file() or git_file.is_symlink():
        rec["blockers"].append("not a linked worktree (.git is not a regular file)")
        return rec

    rc_gd, gd_out, _ = run_cmd(["git", "-C", str(checkout), "rev-parse", "--absolute-git-dir"], timeout=30)
    rc_cd, cd_out, _ = run_cmd(
        ["git", "-C", str(checkout), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        timeout=30,
    )
    if rc_gd != 0 or rc_cd != 0:
        rec["blockers"].append("git rev-parse failed")
        return rec
    git_dir = Path(gd_out.strip())
    common_dir = Path(cd_out.strip())
    common_repo = common_dir.parent if common_dir.name == ".git" else common_dir

    rc_wl, wl_out, _ = run_cmd(["git", "-C", str(checkout), "worktree", "list", "--porcelain"], timeout=60)
    registered = [ln[9:] for ln in wl_out.splitlines() if ln.startswith("worktree ")]
    if rc_wl != 0 or real not in registered:
        rec["blockers"].append("not registered in git worktree list")
        return rec

    # Ownership check
    own = check_owners_for_checkout(checkout, tool, t3_state, codex_state, now, limits)
    rec["owners"] = {
        "t3": own["t3_owner_ids"],
        "codex": own["codex_owner_ids"],
        "titles": own["titles"],
        "all_settled": own["all_owners_settled"],
    }
    rec["blockers"].extend(own["owner_blockers"])

    # Unowned Codex checkout: require git metadata staleness > codexStaleDays
    if tool == "codex" and not own["codex_owner_ids"]:
        mtimes: List[float] = []
        for mf in ("HEAD", "index", "logs/HEAD"):
            mp = git_dir / mf
            if mp.exists():
                try:
                    mtimes.append(mp.stat().st_mtime)
                except OSError:
                    pass
        if not mtimes or (now - max(mtimes)) <= limits["codexStaleDays"] * 86400:
            rec["blockers"].append(f"unowned Codex checkout not stale (<{limits['codexStaleDays']}d)")

    # Git HEAD, branch, status
    rc_h, head_out, _ = run_cmd(["git", "-C", str(checkout), "rev-parse", "HEAD"], timeout=30)
    if rc_h != 0 or not head_out.strip():
        rec["blockers"].append("git rev-parse HEAD failed")
        return rec
    head = head_out.strip()
    rec["head"] = head

    rc_b, br_out, _ = run_cmd(["git", "-C", str(checkout), "symbolic-ref", "-q", "--short", "HEAD"], timeout=30)
    branch = br_out.strip() if rc_b == 0 and br_out.strip() else None
    rec["branch"] = branch

    in_prog = git_in_progress_op(git_dir)
    if in_prog:
        rec["blockers"].append(f"git operation in progress ({in_prog})")

    rc_st, st_out, _ = run_cmd(
        ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"],
        timeout=300,
    )
    if rc_st != 0:
        rec["blockers"].append("git status failed")
        return rec
    status_lines = [ln for ln in st_out.splitlines() if ln.strip()]
    is_dirty = bool(status_lines)

    sub_err = has_embedded_git_or_submodules(checkout, status_lines)
    if sub_err:
        rec["blockers"].append(sub_err)

    tool_cfg = config.get(tool, {})
    allow_gh = bool(tool_cfg.get("allowGhPrLookup", False)) and not rec["blockers"] and not is_dirty
    save_settled = bool(tool_cfg.get("saveSettledWork", False))

    recovery_ev, recovery_err = check_commit_recovery(checkout, head, branch, tool, allow_gh, env)
    needs_save_branch = False
    if is_dirty or recovery_ev is None:
        if save_settled and own["all_owners_settled"] and not in_prog and not sub_err:
            needs_save_branch = True
        else:
            if is_dirty:
                rec["blockers"].append(f"dirty/untracked ({len(status_lines)} entries)")
            if recovery_ev is None and recovery_err:
                rec["blockers"].append(recovery_err)

    if rec["blockers"]:
        return rec

    # Open files / cwd check
    clean_lsof, lsof_reason = lsof_is_clean(checkout, is_dir=True)
    if not clean_lsof:
        rec["blockers"].append(lsof_reason)
        return rec

    # Ignored-file plan (checked BEFORE creating any do-not-merge branch!)
    ig_plan = plan_ignored_files(checkout)
    if ig_plan.get("error"):
        rec["blockers"].append(ig_plan["error"])
        return rec
    if ig_plan["forbidden"]:
        rec["blockers"].append(f"forbidden ignored artifacts ({len(ig_plan['forbidden'])})")
    if ig_plan["special"]:
        rec["blockers"].append(f"special ignored files ({len(ig_plan['special'])})")
    if ig_plan["symlinks"]:
        rec["blockers"].append(f"non-generated ignored symlinks ({len(ig_plan['symlinks'])})")
    if ig_plan["media"]:
        rec["blockers"].append(f"ignored media files ({len(ig_plan['media'])})")
    if ig_plan["backup_bytes"] > limits["backupCapBytes"]:
        rec["blockers"].append(f"ignored backup {ig_plan['backup_bytes']} exceeds cap")
    if rec["blockers"]:
        return rec

    if not apply:
        rec["status"] = "eligible"
        rec["recovery"] = recovery_ev or "will-save-do-not-merge-branch"
        rec["needs_save_branch"] = needs_save_branch
        rec["backup_bytes"] = ig_plan["backup_bytes"]
        rec["generated_files"] = ig_plan["gen_files"]
        return rec

    # --- Apply path ---
    # 1. If settled-owner work needs saving, create local do-not-merge/* branch & commit (never push)
    save_branch: Optional[str] = None
    if needs_save_branch:
        frag = branch or f"{checkout.parent.name}-{checkout.name}"
        save_branch, sb_err = pick_unique_save_branch(checkout, frag)
        if sb_err or not save_branch:
            rec["blockers"].append(sb_err or "save branch failed")
            return rec
        rc_cb, _, err_cb = run_cmd(["git", "-C", str(checkout), "checkout", "-b", save_branch], timeout=60)
        if rc_cb != 0:
            rec["blockers"].append(f"git checkout -b {save_branch} failed: {err_cb.strip()[:120]}")
            return rec
        if is_dirty:
            rc_add, _, err_add = run_cmd(["git", "-C", str(checkout), "add", "-A"], timeout=300)
            if rc_add != 0:
                rec["status"] = "failed"
                rec["error"] = f"git add -A failed: {err_add.strip()[:120]}"
                return rec
            rc_staged, _, _ = run_cmd(["git", "-C", str(checkout), "diff", "--cached", "--quiet"], timeout=60)
            if rc_staged == 1:
                commit_cmd = ["git", "-C", str(checkout), "-c", "core.hooksPath=/dev/null"]
                rc_un, un_out, _ = run_cmd(["git", "-C", str(checkout), "config", "user.name"], timeout=15)
                rc_ue, ue_out, _ = run_cmd(["git", "-C", str(checkout), "config", "user.email"], timeout=15)
                if rc_un != 0 or not un_out.strip():
                    commit_cmd += ["-c", "user.name=disk-cleanup"]
                if rc_ue != 0 or not ue_out.strip():
                    commit_cmd += ["-c", "user.email=disk-cleanup@local"]
                commit_cmd += [
                    "commit", "--no-verify", "-m",
                    f"disk-cleanup: preserve settled-owner work from {checkout.name}",
                ]
                rc_cm, _, err_cm = run_cmd(commit_cmd, timeout=300)
                if rc_cm != 0:
                    rec["status"] = "failed"
                    rec["error"] = f"git commit failed: {err_cm.strip()[:120]}"
                    return rec
        rc_vh, new_head_out, _ = run_cmd(["git", "-C", str(checkout), "rev-parse", "HEAD"], timeout=30)
        rc_vr, ref_sha_out, _ = run_cmd(
            ["git", "-C", str(checkout), "rev-parse", f"refs/heads/{save_branch}"], timeout=30
        )
        rc_vst, vst_out, _ = run_cmd(
            ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"], timeout=120
        )
        if rc_vh != 0 or rc_vr != 0 or new_head_out.strip() != ref_sha_out.strip() or rc_vst != 0 or vst_out.strip():
            rec["status"] = "failed"
            rec["error"] = "do-not-merge branch verification failed"
            return rec
        head = new_head_out.strip()
        rec["head"] = head
        rec["saved_branch"] = save_branch
        recovery_ev = f"local-branch:{save_branch}"

    # 2. Back up non-generated ignored regular files with sha256 verification
    backup_info: Optional[Dict[str, Any]] = None
    if ig_plan["backup"]:
        label = f"{checkout.parent.name}-{checkout.name}"
        backup_info, b_err = backup_files_verified(
            checkout,
            [(rel, sz) for rel, sz in ig_plan["backup"]],
            recovery_root,
            label,
            {"head": head, "tool": tool, "saved_branch": save_branch},
            limits["backupCapBytes"],
            limits["freeReserveBytes"],
            config.get("volume", "/System/Volumes/Data"),
        )
        if b_err:
            rec["blockers"].append(b_err)
            return rec

    # 3. Immediate recheck right before removal
    t3_cfg_all = config.get("t3") or {}
    cx_cfg_all = config.get("codex") or {}
    fresh_t3, t3_err = (
        load_t3_state(expand(t3_cfg_all["dbPath"]))
        if t3_cfg_all.get("enabled", True) and t3_cfg_all.get("dbPath")
        else (None, None)
    )
    fresh_cx, cx_err = (
        load_codex_state(expand(cx_cfg_all["dbPath"]))
        if cx_cfg_all.get("enabled", True) and cx_cfg_all.get("dbPath")
        else (None, None)
    )
    if t3_err or cx_err:
        rec["blockers"].append(t3_err or cx_err or "db recheck failed")
        return rec
    own2 = check_owners_for_checkout(checkout, tool, fresh_t3, fresh_cx, time.time(), limits)
    if own2["owner_blockers"]:
        rec["blockers"].append("owner changed before removal: " + ", ".join(own2["owner_blockers"]))
        return rec
    rc_h2, head2_out, _ = run_cmd(["git", "-C", str(checkout), "rev-parse", "HEAD"], timeout=30)
    rc_s2, st2_out, _ = run_cmd(
        ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"], timeout=120
    )
    if rc_h2 != 0 or head2_out.strip() != head or rc_s2 != 0 or st2_out.strip():
        rec["blockers"].append("git state changed before removal")
        return rec
    clean_lsof2, lsof_reason2 = lsof_is_clean(checkout, is_dir=True)
    if not clean_lsof2:
        rec["blockers"].append(f"recheck lsof: {lsof_reason2}")
        return rec

    # 4. Snapshot branch refs and remove without --force
    rc_br1, br_before, _ = run_cmd(
        ["git", "-C", str(common_repo), "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"],
        timeout=30,
    )
    if rc_br1 != 0:
        rec["blockers"].append("branch ref snapshot failed")
        return rec

    free_before_kib, _ = df_volume_kib(config.get("volume", "/System/Volumes/Data"))
    rc_rm, _, err_rm = run_cmd(["git", "-C", str(common_repo), "worktree", "remove", str(checkout)], timeout=300)
    if rc_rm != 0:
        rec["status"] = "failed"
        rec["error"] = f"git worktree remove refused: {err_rm.strip()[:200]}"
        return rec
    free_after_kib, _ = df_volume_kib(config.get("volume", "/System/Volumes/Data"))

    rc_br2, br_after, _ = run_cmd(
        ["git", "-C", str(common_repo), "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"],
        timeout=30,
    )
    rc_wl2, wl2_out, _ = run_cmd(["git", "-C", str(common_repo), "worktree", "list", "--porcelain"], timeout=60)
    still_reg = f"worktree {real}" in wl2_out.splitlines()

    before_refs = dict(ln.split(" ", 1) for ln in br_before.splitlines() if " " in ln)
    after_refs = dict(ln.split(" ", 1) for ln in br_after.splitlines() if " " in ln)
    no_ref_deleted = set(before_refs.keys()).issubset(set(after_refs.keys()))
    own_branch = save_branch or branch
    own_branch_ok = (
        own_branch is None
        or after_refs.get(f"refs/heads/{own_branch}") == head
    )

    rec["status"] = "removed"
    rec["recovery"] = recovery_ev
    rec["absent"] = not checkout.exists()
    rec["still_registered"] = still_reg
    rec["branch_refs_intact"] = (rc_br2 == 0 and no_ref_deleted and own_branch_ok)
    rec["generated_files_discarded"] = ig_plan["gen_files"]
    rec["backup"] = backup_info
    if free_before_kib is not None and free_after_kib is not None:
        rec["df_delta_bytes"] = (free_after_kib - free_before_kib) * 1024
    if not rec["absent"] or still_reg or not rec["branch_refs_intact"]:
        rec["status"] = "failed"
        rec["error"] = "post-removal verification failed"
    return rec


# ---------------------------------------------------------------------------
# Temporary XCTest attachments (delegates to sibling test_attachments.py)
# ---------------------------------------------------------------------------


def load_test_attachments_module() -> Any:
    script = Path(__file__).resolve().parent / "test_attachments.py"
    spec = importlib.util.spec_from_file_location("test_attachments", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_test_attachments(
    config: Dict[str, Any],
    apply: bool,
    env: Dict[str, str],
) -> Dict[str, Any]:
    ta_cfg = config.get("testAttachments") or {}
    policy_str = ta_cfg.get("policyPath")
    if not policy_str:
        return {"status": "unconfigured", "expired": 0, "removed": 0}
    policy_path = expand(policy_str)
    if not policy_path.exists():
        return {"status": "blocker", "error": f"policy file missing: {policy_path}", "expired": 0, "removed": 0}
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "blocker", "error": f"invalid policy JSON: {exc}", "expired": 0, "removed": 0}

    current_host = socket.gethostname()
    if policy.get("host") != current_host:
        return {
            "status": "blocker",
            "error": f"policy host {policy.get('host')} != current hostname {current_host}",
            "expired": 0,
            "removed": 0,
        }

    days = policy.get("retentionDays", 30)
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        return {"status": "blocker", "error": "invalid retentionDays in policy", "expired": 0, "removed": 0}

    try:
        mod = load_test_attachments_module()
        cutoff = time.time() - days * 86400
        devices_root = Path.home() / "Library/Developer/CoreSimulator/Devices"
        targets = mod.inspect(devices_root, cutoff, os.getuid())
    except Exception as exc:
        return {"status": "blocker", "error": f"inspect failed: {exc}", "expired": 0, "removed": 0}

    expired = sum(len(t["files"]) for t in targets)
    blocked = [
        {"root": t["root"], "reasons": t["blocked"]}
        for t in targets
        if t.get("blocked")
    ]
    result: Dict[str, Any] = {
        "status": "inspected",
        "enabled": bool(policy.get("enabled") is True),
        "retention_days": days,
        "expired": expired,
        "expired_bytes": sum(f["allocatedBytes"] for t in targets for f in t["files"]),
        "removed": 0,
        "blocked": blocked,
        "receipt": None,
    }

    if not apply or expired == 0 or policy.get("enabled") is not True:
        return result

    apple_bin = expand(ta_cfg.get("appleSessionBin", "~/.local/bin/apple-session"))
    if not apple_bin.exists():
        result["status"] = "skipped"
        result["skip_reason"] = f"apple-session missing: {apple_bin}"
        return result

    rc_st, st_out, st_err = run_cmd([str(apple_bin), "status"], timeout=30, env=env)
    if rc_st != 0:
        result["status"] = "skipped"
        result["skip_reason"] = f"apple-session status failed: {st_err.strip()[:120]}"
        return result
    try:
        qstate = json.loads(st_out)
    except json.JSONDecodeError:
        result["status"] = "skipped"
        result["skip_reason"] = "apple-session status invalid JSON"
        return result
    if (
        qstate.get("owner")
        or qstate.get("waiting")
        or qstate.get("recovery_required")
        or qstate.get("legacy_owner_unknown")
    ):
        result["status"] = "skipped"
        result["skip_reason"] = "apple_session_busy"
        return result

    audits_dir = expand(config.get("auditsDir", "~/.config/disk-cleanup/audits"))
    audits_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = audits_dir / f"test-attachments-apply-{now_stamp()}.json"
    script_path = Path(__file__).resolve().parent / "test_attachments.py"
    rc_ap, _, err_ap = run_cmd(
        [
            str(apple_bin), "run",
            "--app", "Disk Cleanup",
            "--worktree", str(audits_dir),
            "--",
            sys.executable, str(script_path),
            "--policy", str(policy_path),
            "--receipt", str(receipt_path),
            "--apply",
        ],
        timeout=300,
        env=env,
    )
    result["receipt"] = str(receipt_path) if receipt_path.exists() else None
    if receipt_path.exists():
        try:
            rdata = json.loads(receipt_path.read_text(encoding="utf-8"))
            result["status"] = rdata.get("status", "unknown")
            result["removed"] = sum(len(x.get("files", [])) for x in rdata.get("removed", []))
            result["blocked"] = rdata.get("blocked", [])
            result["df_delta_bytes"] = rdata.get("netFreeBytesChange")
        except (OSError, json.JSONDecodeError):
            result["status"] = "failed"
            result["error"] = "could not parse apply receipt"
    if rc_ap != 0 and result["status"] not in ("completed", "completed_with_skips"):
        result["status"] = "failed"
        result["error"] = err_ap.strip()[:200]
    return result


# ---------------------------------------------------------------------------
# Package stores (pnpm store inventory + prune)
# ---------------------------------------------------------------------------


def run_pnpm_store(
    config: Dict[str, Any],
    procs: List[Tuple[str, str]],
    apply: bool,
    env: Dict[str, str],
    du_timeout: int,
) -> Dict[str, Any]:
    pnpm_cfg = config.get("pnpm") or {}
    store_str = pnpm_cfg.get("storePath") or "~/Library/pnpm/store"
    store_path = expand(store_str)
    out: Dict[str, Any] = {
        "store_path": str(store_path),
        "size_bytes": None,
        "live_projects": None,
        "dead_projects": None,
        "prune_enabled": bool(pnpm_cfg.get("prune", False)),
        "pruned": False,
    }
    if not store_path.exists():
        out["status"] = "absent"
        return out

    kib = du_kib(store_path, timeout=du_timeout)
    out["size_bytes"] = kib * 1024 if kib is not None else None

    # Count live and dead symlinks in <store>/v10/projects (or <store>/projects)
    proj_dir = store_path / "v10" / "projects"
    if not proj_dir.is_dir():
        proj_dir = store_path / "projects"
    if proj_dir.is_dir():
        live, dead = 0, 0
        for entry in proj_dir.iterdir():
            if entry.is_symlink():
                tgt = os.readlink(entry)
                resolved = os.path.normpath(os.path.join(str(proj_dir), tgt))
                if os.path.exists(resolved):
                    live += 1
                else:
                    dead += 1
        out["live_projects"] = live
        out["dead_projects"] = dead

    if not out["prune_enabled"]:
        out["status"] = "inventory_only"
        return out
    if any_pkg_install_running(procs):
        out["status"] = "skipped_active_install"
        return out
    if not apply:
        out["status"] = "eligible_for_prune"
        return out

    vol = config.get("volume", "/System/Volumes/Data")
    free_before_kib, _ = df_volume_kib(vol)
    rc, stdout, stderr = run_cmd(["pnpm", "store", "prune"], cwd=str(Path.home()), timeout=300, env=env)
    free_after_kib, _ = df_volume_kib(vol)
    if rc != 0:
        out["status"] = "failed"
        out["error"] = (stderr or stdout).strip()[:200]
        return out
    out["status"] = "pruned"
    out["pruned"] = True
    out["summary"] = " | ".join(ln.strip() for ln in stdout.splitlines() if ln.strip())[:240]
    if free_before_kib is not None and free_after_kib is not None:
        out["df_delta_bytes"] = (free_after_kib - free_before_kib) * 1024
    return out


def run_npm_cache(
    config: Dict[str, Any],
    procs: List[Tuple[str, str]],
    apply: bool,
    env: Dict[str, str],
    du_timeout: int,
) -> Dict[str, Any]:
    npm_cfg = config.get("npm") or {}
    cache_path = expand(npm_cfg.get("cachePath") or "~/.npm/_cacache")
    min_bytes = int(npm_cfg.get("minCacheBytes", 512 * 1024 * 1024))
    out: Dict[str, Any] = {
        "cache_path": str(cache_path),
        "size_bytes": None,
        "clean_enabled": bool(npm_cfg.get("cleanCache", False)),
        "cleaned": False,
    }
    if not cache_path.exists():
        out["status"] = "absent"
        return out
    kib = du_kib(cache_path, timeout=du_timeout)
    size_bytes = kib * 1024 if kib is not None else None
    out["size_bytes"] = size_bytes
    if not out["clean_enabled"]:
        out["status"] = "inventory_only"
        return out
    if size_bytes is None or size_bytes < min_bytes:
        out["status"] = "below_threshold"
        return out
    if any_pkg_install_running(procs):
        out["status"] = "skipped_active_install"
        return out
    if not apply:
        out["status"] = "eligible_for_clean"
        return out

    vol = config.get("volume", "/System/Volumes/Data")
    f0, _ = df_volume_kib(vol)
    rc, stdout, stderr = run_cmd(["npm", "cache", "clean", "--force"], cwd=str(Path.home()), timeout=300, env=env)
    f1, _ = df_volume_kib(vol)
    if rc != 0:
        out["status"] = "failed"
        out["error"] = (stderr or stdout).strip()[:200]
        return out
    out["status"] = "cleaned"
    out["cleaned"] = True
    if f0 is not None and f1 is not None:
        out["df_delta_bytes"] = (f1 - f0) * 1024
    return out


# ---------------------------------------------------------------------------
# Safe tree validation helpers for caches & agent scratch folders
# ---------------------------------------------------------------------------


def inspect_tree_safety(
    root: Path,
    allow_internal_symlinks: bool = False,
    forbid_artifacts: bool = True,
) -> Dict[str, Any]:
    """Walk a directory without following symlinks; report newest mtime and hazards."""
    real_root = os.path.realpath(str(root))
    newest_mtime: Optional[float] = None
    file_count = 0
    total_bytes = 0
    hazards: List[str] = []
    regular_files: List[Tuple[str, int]] = []
    uid = os.getuid()

    try:
        st_root = os.lstat(root)
        if st_root.st_uid != uid or stat.S_ISLNK(st_root.st_mode):
            return {"hazards": ["root symlink or uid mismatch"], "newest_mtime": None, "file_count": 0, "total_bytes": 0, "regular_files": []}
    except OSError as exc:
        return {"hazards": [f"stat root failed: {exc}"], "newest_mtime": None, "file_count": 0, "total_bytes": 0, "regular_files": []}

    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        dp = Path(dirpath)
        # Check subdirectories (including symlinked dirs)
        safe_dirs: List[str] = []
        for dn in dirnames:
            sub = dp / dn
            rel = str(sub.relative_to(root))
            lower_dn = dn.lower()
            if forbid_artifacts and (lower_dn.endswith(FORBID_EXTS) or lower_dn in FORBID_DIR_NAMES):
                hazards.append(f"forbidden dir: {rel}")
                continue
            try:
                st = os.lstat(sub)
            except OSError as exc:
                hazards.append(f"stat failed: {rel} ({exc})")
                continue
            if st.st_uid != uid:
                hazards.append(f"uid mismatch: {rel}")
                continue
            if stat.S_ISLNK(st.st_mode):
                tgt = os.readlink(sub)
                resolved = os.path.realpath(os.path.join(dirpath, tgt))
                inside = resolved == real_root or resolved.startswith(real_root + "/")
                if not allow_internal_symlinks or os.path.isabs(tgt) or not inside:
                    hazards.append(f"unsafe symlink dir: {rel}")
                continue
            if not stat.S_ISDIR(st.st_mode):
                hazards.append(f"special entry: {rel}")
                continue
            safe_dirs.append(dn)
        dirnames[:] = safe_dirs

        for fn in filenames:
            fp = dp / fn
            rel = str(fp.relative_to(root))
            lower_fn = fn.lower()
            if forbid_artifacts and lower_fn.endswith(FORBID_EXTS):
                hazards.append(f"forbidden file: {rel}")
                continue
            try:
                st = os.lstat(fp)
            except OSError as exc:
                hazards.append(f"stat failed: {rel} ({exc})")
                continue
            if st.st_uid != uid:
                hazards.append(f"uid mismatch: {rel}")
                continue
            if stat.S_ISLNK(st.st_mode):
                tgt = os.readlink(fp)
                resolved = os.path.realpath(os.path.join(dirpath, tgt))
                inside = resolved == real_root or resolved.startswith(real_root + "/")
                if not allow_internal_symlinks or os.path.isabs(tgt) or not inside:
                    hazards.append(f"unsafe symlink: {rel}")
                continue
            if not stat.S_ISREG(st.st_mode):
                hazards.append(f"special file: {rel}")
                continue
            file_count += 1
            total_bytes += st.st_size
            regular_files.append((rel, st.st_size))
            if newest_mtime is None or st.st_mtime > newest_mtime:
                newest_mtime = st.st_mtime

    if newest_mtime is None:
        newest_mtime = st_root.st_mtime

    return {
        "hazards": hazards,
        "newest_mtime": newest_mtime,
        "file_count": file_count,
        "total_bytes": total_bytes,
        "regular_files": regular_files,
    }


def is_safe_note_file(rel: str, size: int, max_bytes: int) -> bool:
    lower = rel.lower()
    if not (lower.endswith(".md") or lower.endswith(".txt")):
        return False
    if size > max_bytes:
        return False
    if any(tok in lower for tok in SECRET_NAME_TOKENS):
        return False
    return True


def run_agent_cache_folders(
    config: Dict[str, Any],
    limits: Dict[str, Any],
    apply: bool,
) -> List[Dict[str, Any]]:
    cfg = config.get("agentCacheFolders") or {}
    if not cfg.get("enabled"):
        return []
    prefixes = [p for p in cfg.get("projectPrefixes", []) if isinstance(p, str) and p.strip()]
    if not prefixes:
        return []
    root = expand(cfg.get("root", "~/.cache"))
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return []
    excludes = set(cfg.get("excludeNames", []))
    recovery_root = expand(config.get("recoveryRoot", "~/.config/disk-cleanup/recovery"))
    cutoff = time.time() - limits["cacheAgeDays"] * 86400
    results: List[Dict[str, Any]] = []

    for child in sorted(root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        if child.name in excludes or not any(child.name.startswith(p) for p in prefixes):
            continue
        if is_protected_path(child, config):
            results.append({"path": str(child), "status": "retained", "reason": "protected path"})
            continue

        info = inspect_tree_safety(child, allow_internal_symlinks=False, forbid_artifacts=True)
        entry: Dict[str, Any] = {
            "path": str(child),
            "size_bytes": info["total_bytes"],
            "status": "retained",
        }
        if info["hazards"]:
            entry["reason"] = "; ".join(info["hazards"][:3])
            results.append(entry)
            continue
        if info["newest_mtime"] is None or info["newest_mtime"] >= cutoff:
            entry["reason"] = f"newest file within {limits['cacheAgeDays']}d"
            results.append(entry)
            continue
        clean_lsof, lsof_reason = lsof_is_clean(child, is_dir=True)
        if not clean_lsof:
            entry["reason"] = lsof_reason
            results.append(entry)
            continue

        notes = [
            (rel, sz) for rel, sz in info["regular_files"]
            if is_safe_note_file(rel, sz, limits["agentCacheNoteMaxBytes"])
        ]
        if not apply:
            entry["status"] = "eligible"
            entry["notes_to_backup"] = len(notes)
            results.append(entry)
            continue

        backup_info = None
        if notes:
            backup_info, b_err = backup_files_verified(
                child,
                notes,
                recovery_root,
                f"cache-{child.name}",
                {"category": "agent-cache-folder"},
                limits["backupCapBytes"],
                limits["freeReserveBytes"],
                config.get("volume", "/System/Volumes/Data"),
                subdir_name="notes",
            )
            if b_err:
                entry["reason"] = b_err
                results.append(entry)
                continue

        # Recheck immediately before removal
        info2 = inspect_tree_safety(child, allow_internal_symlinks=False, forbid_artifacts=True)
        clean_lsof2, lsof_reason2 = lsof_is_clean(child, is_dir=True)
        if info2["hazards"] or info2["newest_mtime"] is None or info2["newest_mtime"] >= cutoff or not clean_lsof2:
            entry["reason"] = "changed during recheck: " + (lsof_reason2 or "mtime/hazard")
            results.append(entry)
            continue

        vol = config.get("volume", "/System/Volumes/Data")
        free_before_kib, _ = df_volume_kib(vol)
        try:
            shutil.rmtree(child)
        except OSError as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            results.append(entry)
            continue
        free_after_kib, _ = df_volume_kib(vol)
        entry["status"] = "removed"
        entry["backup"] = backup_info
        if free_before_kib is not None and free_after_kib is not None:
            entry["df_delta_bytes"] = (free_after_kib - free_before_kib) * 1024
        results.append(entry)
    return results


# ---------------------------------------------------------------------------
# Safe regenerable caches (>7 days)
# ---------------------------------------------------------------------------


def run_project_registered_caches(
    config: Dict[str, Any],
    limits: Dict[str, Any],
    procs: List[Tuple[str, str]],
    apply: bool,
    check_failures: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    caches_cfg = config.get("caches") or {}
    marker_names = caches_cfg.get("projectRegisteredMarkerNames") or []
    if not marker_names:
        return []

    search_roots: List[Path] = []
    if config.get("projectsRoot"):
        search_roots.append(expand(config["projectsRoot"]))
    t3_wt = config.get("t3", {}).get("worktreesRoot")
    if t3_wt:
        search_roots.append(expand(t3_wt))
    for cw in config.get("codex", {}).get("worktreesRoots", []):
        search_roots.append(expand(cw))

    cutoff = time.time() - limits["cacheAgeDays"] * 86400
    build_busy = any_build_process_running(procs)
    results: List[Dict[str, Any]] = []
    seen: Set[str] = set()

    for root in search_roots:
        if not root.exists() or root.is_symlink():
            continue
        for pat in ("*/build/DerivedData", "*/*/build/DerivedData", "*/*/*/build/DerivedData"):
            for dd_str in glob.glob(str(root / pat)):
                dd = Path(dd_str)
                if dd.is_symlink() or not dd.is_dir():
                    continue
                real_dd = os.path.realpath(str(dd))
                if real_dd in seen:
                    continue
                marker: Optional[Path] = None
                for mn in marker_names:
                    cand = dd / mn
                    if cand.is_file() and not cand.is_symlink():
                        marker = cand
                        break
                if marker is None:
                    continue
                seen.add(real_dd)
                entry: Dict[str, Any] = {"path": str(dd), "marker": marker.name, "status": "retained"}
                # Never delete copies inside recovery roots
                if "worktree-recovery" in real_dd or "/recovery/" in real_dd:
                    entry["reason"] = "inside recovery root"
                    results.append(entry)
                    continue
                try:
                    mdata = json.loads(marker.read_text(encoding="utf-8"))
                    st_dd = os.lstat(dd)
                except (OSError, json.JSONDecodeError) as exc:
                    entry["reason"] = f"marker unreadable: {exc}"
                    results.append(entry)
                    continue
                m_path = mdata.get("path") or mdata.get("realPath") or mdata.get("cachePath")
                m_inode = mdata.get("inode") if "inode" in mdata else mdata.get("ino")
                if not m_path or os.path.realpath(str(m_path)) != real_dd or m_inode != st_dd.st_ino:
                    entry["reason"] = "marker path or inode mismatch"
                    results.append(entry)
                    continue
                if build_busy:
                    entry["reason"] = "build process active"
                    results.append(entry)
                    continue
                info = inspect_tree_safety(dd, allow_internal_symlinks=True, forbid_artifacts=True)
                entry["size_bytes"] = info["total_bytes"]
                if info["hazards"]:
                    entry["reason"] = "; ".join(info["hazards"][:3])
                    results.append(entry)
                    continue
                if info["newest_mtime"] is None or info["newest_mtime"] >= cutoff:
                    entry["reason"] = f"newest file within {limits['cacheAgeDays']}d"
                    results.append(entry)
                    continue
                clean_lsof, lsof_reason = lsof_is_clean(dd, is_dir=True)
                if not clean_lsof:
                    entry["reason"] = lsof_reason
                    results.append(entry)
                    continue
                if not apply:
                    entry["status"] = "eligible"
                    results.append(entry)
                    continue
                # Recheck
                ok_p, procs2 = get_running_processes(check_failures, "project_registered_cache")
                clean_lsof2, _ = lsof_is_clean(dd, is_dir=True)
                if not ok_p or any_build_process_running(procs2) or not clean_lsof2:
                    entry["reason"] = "became busy before removal"
                    results.append(entry)
                    continue
                vol = config.get("volume", "/System/Volumes/Data")
                f0, _ = df_volume_kib(vol)
                try:
                    shutil.rmtree(dd)
                except OSError as exc:
                    entry["status"] = "failed"
                    entry["error"] = str(exc)
                    results.append(entry)
                    continue
                f1, _ = df_volume_kib(vol)
                entry["status"] = "removed"
                if f0 is not None and f1 is not None:
                    entry["df_delta_bytes"] = (f1 - f0) * 1024
                results.append(entry)
    return results


def codex_build_intermediates(config: Dict[str, Any]):
    """Discover only real directories below Codex's dated per-thread folders."""
    home = Path.home()
    root = home / ".codex/visualizations"
    if not root.exists() or root.resolve() != root:
        return
    device = home.stat().st_dev
    for parent, dirs, files in os.walk(root, followlinks=False):
        path = Path(parent)
        depth = len(path.relative_to(root).parts)
        if "Build" in dirs and "info.plist" in files:
            dirs.clear()  # Never descend into products, dependencies or logs.
            if depth > 4 and os.path.lexists(path / "Build/Intermediates.noindex"):
                yield path / "Build/Intermediates.noindex"
            continue
        allowed = []
        for name in dirs:
            if depth < 4 and not re.fullmatch(
                (r"\d{4}", r"\d{2}", r"\d{2}", r"[\da-f]{8}(-[\da-f]{4}){3}-[\da-f]{12}")[depth], name
            ):
                continue
            if name.startswith(".") or name.lower().endswith(FORBID_EXTS + (".app", ".noindex")):
                continue
            child = path / name
            st = child.lstat()
            if (stat.S_ISDIR(st.st_mode) and st.st_dev == device and st.st_uid == os.getuid()
                    and not is_protected_path(child, config)):
                allowed.append(name)
        dirs[:] = allowed


def is_xcode_intermediate(path: Path) -> bool:
    """Conservatively recognize compiler outputs, including generated asset icons."""
    if len(path.parts) < 2 or any(part.startswith(".") for part in path.parts):
        return False
    if path.parts[0] == "XCBuildData" and not path.suffix:
        return ((path.parent.name == "attachments" and bool(re.fullmatch(r"[0-9a-f]{32}", path.name)))
                or (path.parts[1] == "PIFCache" and path.name.endswith("-json")))
    if path.suffix.lower() in {
        ".o", ".stringsdata", ".dia", ".d", ".swiftconstvalues", ".swiftdeps", ".strings",
        ".h", ".swiftmodule", ".hmap", ".plist", ".swiftconstvaluesfilelist", ".swiftfilelist",
        ".linkfilelist", ".swiftdoc", ".dat", ".swiftsourceinfo", ".dependencystaticmetadatafilelist",
        ".dependencymetadatafilelist", ".modulemap", ".priors", ".msgpack", ".pcm", ".dep",
        ".xcent", ".der", ".timestamp", ".plist_thinned", ".car", ".dylib",
    }:
        return True
    if path.name in {"assetcatalog_dependencies_thinned", "assetcatalog_signature",
                     "assetcatalog_dependencies", "all-product-headers.yaml"}:
        return True
    if path.parts[0] == "XCBuildData":
        return path.name in {"build.db", "prior-build-descriptions.txt", "target-graph.txt",
                             "manifest.json", "build-request.json"}
    if path.parent.name == "DerivedSources":
        return path.name == "resource_bundle_accessor.swift" or path.match("Generated*Symbols*.swift")
    if path.match("assetcatalog_output/*/AppIcon*.png"):
        return True
    if path.name.endswith((".abi.json", "-OutputFileMap.json", "_const_extract_protocols.json", ".pcm.tmp")):
        return True
    if "Objects-normal" in path.parts:
        return (path.parent.name == "Binary" and not path.suffix) or bool(
            re.fullmatch(r"(sources|supplementaryOutputs|outputs|index-unit-outputs|.+-dependencies)-\d+(?:\.json)?", path.name)
        )
    return bool(re.fullmatch(r".+-(DebugDylibInstallName|DebugDylibPath|ExecutorLinkFileList)-normal-\w+\.txt", path.name))


def inspect_codex_intermediates(inter: Path, config: Dict[str, Any], cutoff: float) -> Tuple[int, int]:
    """Validate the DerivedData layout and every entry. Return inode and allocated bytes."""
    home = Path.home()
    device = home.stat().st_dev
    uid = os.getuid()
    if inter.resolve() != inter or is_protected_path(inter, config):
        raise ValueError("redirected or protected path")
    for parent in inter.relative_to(home).parents:
        st = (home / parent).lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or st.st_dev != device:
            raise ValueError("unsafe ancestor")
    meta = inter.parent.parent / "info.plist"
    st = meta.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_dev != device or st.st_size > 65536:
        raise ValueError("unsafe DerivedData metadata")
    if st.st_mtime >= cutoff:
        raise ValueError("recent DerivedData metadata")
    with meta.open("rb") as fh:
        info = plistlib.load(fh)
    workspace = info.get("WorkspacePath") if isinstance(info, dict) else None
    if (not isinstance(workspace, str) or not os.path.isabs(workspace)
            or not workspace.endswith((".xcodeproj", ".xcworkspace"))
            or is_protected_path(Path(workspace), config)):
        raise ValueError("unknown or protected Xcode workspace")
    for protected in config.get("protectedPaths", []):
        if inter in expand(protected).parents:
            raise ValueError("contains protected path")
    tokens = [s.strip().lower() for s in config.get("protectedPathSubstrings", []) if s.strip()]
    pending = [inter]
    root_stat = inter.lstat()
    if not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError("invalid intermediates directory")
    size = 0
    found_db = False
    while pending:
        path = pending.pop()
        st = path.lstat()
        if st.st_uid != uid or st.st_dev != device or stat.S_ISLNK(st.st_mode):
            raise ValueError("unsafe owner, mount or symlink")
        if st.st_mtime >= cutoff:
            raise ValueError("recent build activity")
        if (path.name.lower().endswith(FORBID_EXTS + (".app",)) or path.name.lower() in FORBID_DIR_NAMES
                or any(token in str(path).lower() for token in tokens)):
            raise ValueError("protected artifact")
        if stat.S_ISDIR(st.st_mode):
            pending.extend(path.iterdir())
        elif stat.S_ISREG(st.st_mode) and is_xcode_intermediate(path.relative_to(inter)):
            if path == inter / "XCBuildData/build.db":
                found_db = True
            size += st.st_blocks * 512
        else:
            raise ValueError("unrecognized intermediate: " + str(path.relative_to(inter)))
    if not found_db:
        raise ValueError("missing Xcode build database")
    return root_stat.st_ino, size


def run_codex_intermediates(
    config: Dict[str, Any],
    limits: Dict[str, Any],
    procs: List[Tuple[str, str]],
    apply: bool,
    check_failures: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    if (config.get("caches") or {}).get("cleanCodexVisualizationIntermediates") is not True:
        return []
    cutoff = time.time() - max(7, limits["cacheAgeDays"]) * 86400
    results = []
    try:
        candidates = sorted(codex_build_intermediates(config))
    except OSError as exc:
        return [{"status": "failed", "error": str(exc)}]
    for inter in candidates:
        entry = {"path": str(inter), "status": "retained"}
        results.append(entry)
        try:
            if any_build_process_running(procs):
                raise ValueError("build process active")
            identity = inspect_codex_intermediates(inter, config, cutoff)
            entry["size_bytes"] = identity[1]
            clean, reason = lsof_is_clean(inter)
            if not clean:
                raise ValueError(reason)
            if not apply:
                entry["status"] = "eligible"
                continue
            ok, current = get_running_processes(check_failures, "codex_visualization_intermediates")
            if not ok or any_build_process_running(current) or not lsof_is_clean(inter)[0]:
                raise ValueError("cannot verify inactivity")
            volume = config.get("volume", "/System/Volumes/Data")
            before, _ = df_volume_kib(volume)
            if (not shutil.rmtree.avoids_symlink_attacks
                    or inspect_codex_intermediates(inter, config, cutoff) != identity):
                raise ValueError("unsafe or changed directory")
        except (OSError, RuntimeError, ValueError, ExpatError, plistlib.InvalidFileException) as exc:
            entry["reason"] = str(exc)
            continue
        try:
            shutil.rmtree(inter)
            after, _ = df_volume_kib(volume)
            if before is not None and after is not None:
                entry["df_delta_bytes"] = (after - before) * 1024
            if os.path.lexists(inter):
                raise OSError("intermediates still present")
            entry["status"] = "removed"
        except OSError as exc:
            entry.update(status="failed", error=str(exc))
    return results


def run_xcodebuildmcp_intermediates(
    config: Dict[str, Any],
    limits: Dict[str, Any],
    procs: List[Tuple[str, str]],
    apply: bool,
    check_failures: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    caches_cfg = config.get("caches") or {}
    if not caches_cfg.get("cleanXcodeBuildMcpIntermediates", False):
        return []
    ws_root = Path.home() / "Library/Developer/XcodeBuildMCP/workspaces"
    if not ws_root.exists() or ws_root.is_symlink():
        return []
    cutoff = time.time() - limits["cacheAgeDays"] * 86400
    build_busy = any_build_process_running(procs)
    results: List[Dict[str, Any]] = []

    for inter_str in sorted(glob.glob(str(ws_root / "*/DerivedData/*/Build/Intermediates.noindex"))):
        inter = Path(inter_str)
        if inter.is_symlink() or not inter.is_dir():
            continue
        if is_protected_path(inter, config):
            results.append({"path": str(inter), "status": "retained", "reason": "protected path"})
            continue
        entry: Dict[str, Any] = {"path": str(inter), "status": "retained"}
        if build_busy:
            entry["reason"] = "build process active"
            results.append(entry)
            continue
        info = inspect_tree_safety(inter, allow_internal_symlinks=True, forbid_artifacts=True)
        entry["size_bytes"] = info["total_bytes"]
        if info["hazards"]:
            entry["reason"] = "; ".join(info["hazards"][:3])
            results.append(entry)
            continue
        if info["newest_mtime"] is None or info["newest_mtime"] >= cutoff:
            entry["reason"] = f"newest file within {limits['cacheAgeDays']}d"
            results.append(entry)
            continue
        clean_lsof, lsof_reason = lsof_is_clean(inter, is_dir=True)
        if not clean_lsof:
            entry["reason"] = lsof_reason
            results.append(entry)
            continue
        if not apply:
            entry["status"] = "eligible"
            results.append(entry)
            continue
        ok_p, procs2 = get_running_processes(check_failures, "xcodebuildmcp_intermediates")
        clean_lsof2, _ = lsof_is_clean(inter, is_dir=True)
        if not ok_p or any_build_process_running(procs2) or not clean_lsof2:
            entry["reason"] = "became busy before removal"
            results.append(entry)
            continue
        vol = config.get("volume", "/System/Volumes/Data")
        f0, _ = df_volume_kib(vol)
        try:
            shutil.rmtree(inter)
        except OSError as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            results.append(entry)
            continue
        f1, _ = df_volume_kib(vol)
        entry["status"] = "removed"
        if f0 is not None and f1 is not None:
            entry["df_delta_bytes"] = (f1 - f0) * 1024
        results.append(entry)
    return results


def run_safe_cache_subdirs(
    config: Dict[str, Any],
    limits: Dict[str, Any],
    procs: List[Tuple[str, str]],
    apply: bool,
) -> List[Dict[str, Any]]:
    """Clean aged (>7d) direct children inside explicitly configured disposable cache subdirs."""
    caches_cfg = config.get("caches") or {}
    subdirs = caches_cfg.get("safeSubdirs") or []
    if not subdirs:
        return []

    home = Path.home()
    allowed_parents = [
        os.path.realpath(str(home / "Library/Caches")),
        os.path.realpath(str(home / ".cache")),
    ]

    proc_guards = {
        "homebrew": {"brew"},
        "pip": {"pip", "pip3"},
        "node-gyp": {"node-gyp"},
        "reactnative": {"pod", "xcodebuild"},
    }
    running_comms = {c.lower() for c, _ in procs}
    cutoff = time.time() - limits["cacheAgeDays"] * 86400
    uid = os.getuid()
    results: List[Dict[str, Any]] = []

    for sub_str in subdirs:
        sub = expand(sub_str)
        if not sub.exists() or sub.is_symlink() or not sub.is_dir():
            continue
        real_sub = os.path.realpath(str(sub))
        if not any(real_sub.startswith(ap + "/") for ap in allowed_parents):
            results.append({"path": str(sub), "status": "retained", "reason": "outside allowed cache parents"})
            continue
        if is_protected_path(sub, config):
            results.append({"path": str(sub), "status": "retained", "reason": "protected path"})
            continue

        lower_sub = real_sub.lower()
        busy_tool = None
        for key, guard_procs in proc_guards.items():
            if key in lower_sub and (guard_procs & running_comms):
                busy_tool = key
                break
        if busy_tool:
            results.append({"path": str(sub), "status": "retained", "reason": f"{busy_tool} process running"})
            continue

        eligible_children: List[Tuple[Path, bool, int]] = []
        for child in sorted(sub.iterdir()):
            try:
                st = os.lstat(child)
            except OSError:
                continue
            if st.st_uid != uid or stat.S_ISLNK(st.st_mode):
                continue
            lower_name = child.name.lower()
            if lower_name.endswith(FORBID_EXTS) or lower_name in FORBID_DIR_NAMES:
                continue
            if stat.S_ISREG(st.st_mode):
                if st.st_mtime < cutoff:
                    clean, _ = lsof_is_clean(child, is_dir=False)
                    if clean:
                        eligible_children.append((child, False, st.st_size))
            elif stat.S_ISDIR(st.st_mode):
                info = inspect_tree_safety(child, allow_internal_symlinks=False, forbid_artifacts=True)
                if not info["hazards"] and info["newest_mtime"] is not None and info["newest_mtime"] < cutoff:
                    clean, _ = lsof_is_clean(child, is_dir=True)
                    if clean:
                        eligible_children.append((child, True, info["total_bytes"]))

        if not eligible_children:
            continue

        sum_bytes = sum(sz for _, _, sz in eligible_children)
        if not apply:
            results.append(
                {
                    "path": str(sub),
                    "status": "eligible",
                    "item_count": len(eligible_children),
                    "bytes": sum_bytes,
                }
            )
            continue

        vol = config.get("volume", "/System/Volumes/Data")
        f0, _ = df_volume_kib(vol)
        removed_count = 0
        failed_count = 0
        for child, is_dir, _ in eligible_children:
            clean2, _ = lsof_is_clean(child, is_dir=is_dir)
            if not clean2:
                continue
            try:
                if is_dir:
                    shutil.rmtree(child)
                else:
                    child.unlink()
                removed_count += 1
            except OSError:
                failed_count += 1
        f1, _ = df_volume_kib(vol)
        rec: Dict[str, Any] = {
            "path": str(sub),
            "status": "failed" if (failed_count and not removed_count) else "removed",
            "removed_count": removed_count,
            "failed_count": failed_count,
            "bytes": sum_bytes,
        }
        if f0 is not None and f1 is not None:
            rec["df_delta_bytes"] = (f1 - f0) * 1024
        results.append(rec)
    return results


def run_node_compile_cache(
    config: Dict[str, Any],
    limits: Dict[str, Any],
    apply: bool,
) -> List[Dict[str, Any]]:
    caches_cfg = config.get("caches") or {}
    if not caches_cfg.get("cleanNodeCompileCache", False):
        return []
    rc, out, _ = run_cmd(["getconf", "DARWIN_USER_TEMP_DIR"], timeout=15)
    if rc != 0 or not out.strip():
        return []
    temp_root = Path(os.path.realpath(out.strip()))
    if not temp_root.is_dir():
        return []
    cutoff = time.time() - limits["cacheAgeDays"] * 86400
    results: List[Dict[str, Any]] = []
    for name in ("node-compile-cache", "v8-compile-cache"):
        cand = temp_root / name
        if not cand.exists() or cand.is_symlink() or not cand.is_dir():
            continue
        info = inspect_tree_safety(cand, allow_internal_symlinks=False, forbid_artifacts=True)
        if info["hazards"] or info["newest_mtime"] is None or info["newest_mtime"] >= cutoff:
            continue
        clean, _ = lsof_is_clean(cand, is_dir=True)
        if not clean:
            continue
        if not apply:
            results.append({"path": str(cand), "status": "eligible", "bytes": info["total_bytes"]})
            continue
        vol = config.get("volume", "/System/Volumes/Data")
        f0, _ = df_volume_kib(vol)
        try:
            shutil.rmtree(cand)
        except OSError as exc:
            results.append({"path": str(cand), "status": "failed", "error": str(exc)})
            continue
        f1, _ = df_volume_kib(vol)
        rec: Dict[str, Any] = {"path": str(cand), "status": "removed", "bytes": info["total_bytes"]}
        if f0 is not None and f1 is not None:
            rec["df_delta_bytes"] = (f1 - f0) * 1024
        results.append(rec)
    return results


# ---------------------------------------------------------------------------
# Read-only diagnostics (Claude subagent worktrees, orphaned simulator assets)
# ---------------------------------------------------------------------------


def inventory_claude_subagent_worktrees(projects_root: Optional[Path], du_timeout: int) -> List[Dict[str, Any]]:
    if projects_root is None or not projects_root.is_dir():
        return []
    found: List[Dict[str, Any]] = []
    for wt_str in sorted(glob.glob(str(projects_root / "*/.claude/worktrees/agent-*"))):
        wt = Path(wt_str)
        if wt.is_symlink() or not wt.is_dir():
            continue
        kib = du_kib(wt, timeout=du_timeout)
        rc_h, head, _ = run_cmd(["git", "-C", str(wt), "rev-parse", "HEAD"], timeout=30)
        rc_st, st_out, _ = run_cmd(["git", "-C", str(wt), "status", "--porcelain"], timeout=60)
        found.append(
            {
                "path": str(wt),
                "size_bytes": kib * 1024 if kib is not None else None,
                "head": head.strip() if rc_h == 0 else None,
                "dirty": bool(st_out.strip()) if rc_st == 0 else None,
                "blocker": "unknown Claude Code subagent owner",
            }
        )
    return found


def extract_plist_path(val: Any) -> Optional[str]:
    """Extract a normalized POSIX path from a plain string or NSURL dict in images.plist."""
    raw: Optional[str] = None
    if isinstance(val, str):
        raw = val
    elif isinstance(val, dict) and isinstance(val.get("relative"), str):
        raw = val["relative"]
    if not raw:
        return None
    if raw.startswith("file://"):
        raw = unquote(urlparse(raw).path)
    cleaned = raw.rstrip("/")
    return cleaned or None


def inventory_orphaned_simulator_assets(
    du_timeout: int,
    images_plist: Path = Path("/Library/Developer/CoreSimulator/Images/images.plist"),
    asset_paths: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    if asset_paths is None:
        assets_glob = "/System/Library/AssetsV2/com_apple_MobileAsset_*SimulatorRuntime/*.asset"
        asset_paths = sorted(glob.glob(assets_glob))
    if not asset_paths:
        return []
    registered: Set[str] = set()
    if images_plist.exists():
        try:
            pdata = plistlib.loads(images_plist.read_bytes())
            for img in pdata.get("images", []):
                if not isinstance(img, dict):
                    continue
                for field in ("path", "sourceURL", "sourceParentBundleMountURL"):
                    p = extract_plist_path(img.get(field))
                    if p:
                        registered.add(os.path.realpath(p))
                        registered.add(p)
        except Exception:
            return []
    orphans: List[Dict[str, Any]] = []
    for ap in asset_paths:
        ap_clean = ap.rstrip("/")
        real_ap = os.path.realpath(ap_clean)
        if any(
            reg == ap_clean
            or reg == real_ap
            or reg.startswith(ap_clean + "/")
            or reg.startswith(real_ap + "/")
            for reg in registered
        ):
            continue
        ver = None
        info_plist = Path(ap_clean) / "Info.plist"
        if info_plist.exists():
            try:
                ver = plistlib.loads(info_plist.read_bytes()).get("MobileAssetProperties", {}).get("Build")
            except Exception:
                ver = None
        kib = du_kib(Path(ap_clean), timeout=du_timeout)
        orphans.append(
            {
                "path": ap_clean,
                "version": ver,
                "size_bytes": kib * 1024 if kib is not None else None,
            }
        )
    return orphans


# ---------------------------------------------------------------------------
# Alert evaluation, deduplication, and T3 escalation
# ---------------------------------------------------------------------------


def load_alert_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"active": {}, "notified_checkouts": {}, "last_recovery_bytes": None, "last_scheduled_counts": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"active": {}, "notified_checkouts": {}, "last_recovery_bytes": None, "last_scheduled_counts": {}}


def evaluate_alerts(
    run_record: Dict[str, Any],
    prev_finish: Optional[Dict[str, Any]],
    alert_state: Dict[str, Any],
    thresholds: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Compute newly actionable alerts and the next alert_state snapshot."""
    new_state = json.loads(json.dumps(alert_state))
    active = new_state.setdefault("active", {})
    notified_checkouts = new_state.setdefault("notified_checkouts", {})
    new_alerts: List[Dict[str, Any]] = []

    def emit_once(key: str, fingerprint: str, message: str, detail: Any = None) -> None:
        if active.get(key) != fingerprint:
            active[key] = fingerprint
            new_alerts.append({"key": key, "message": message, "detail": detail})

    # 1. Blockers
    blockers = run_record.get("blockers") or []
    if blockers:
        fp = hashlib.sha256(json.dumps(sorted(blockers)).encode()).hexdigest()[:16]
        emit_once("blockers", fp, f"Cleanup blocker(s): {'; '.join(blockers[:3])}", blockers)
    else:
        active.pop("blockers", None)

    # 2. Cleanup failures
    failures = run_record.get("failures") or []
    if failures:
        fp = hashlib.sha256(json.dumps(failures, sort_keys=True).encode()).hexdigest()[:16]
        emit_once("failures", fp, f"Cleanup failure(s): {len(failures)} item(s)", failures)
    else:
        active.pop("failures", None)

    # 3. Meaningful verified reclaim >= 5 GiB
    reclaimed = run_record.get("verified_reclaimed_bytes") or 0
    if reclaimed >= thresholds["notifyReclaimedBytes"]:
        new_alerts.append(
            {
                "key": "large_reclaim",
                "message": f"Reclaimed {reclaimed / (1024**3):.2f} GiB across {len(run_record.get('removed', []))} item(s)",
                "detail": {"reclaimed_bytes": reclaimed},
            }
        )

    # 4. Low free space (< 25 GiB) with step-down re-alerting
    free_after_kib = run_record.get("free_kib_after")
    if free_after_kib is not None:
        free_after = free_after_kib * 1024
        if free_after < thresholds["lowFreeBytes"]:
            if free_after < thresholds["criticalFreeBytes"]:
                cur = {"severity": 2, "bucket": int(free_after // (1024**3))}
            else:
                step = max(thresholds["lowFreeStepDownBytes"], 1)
                cur = {"severity": 1, "bucket": int(free_after // step)}
            prev = active.get("low_free")
            worsened = (
                not isinstance(prev, dict)
                or cur["severity"] > prev.get("severity", 0)
                or (cur["severity"] == prev.get("severity") and cur["bucket"] < prev.get("bucket", 10**9))
            )
            if worsened:
                active["low_free"] = cur
                new_alerts.append(
                    {
                        "key": "low_free",
                        "message": f"Free space is {free_after / (1024**3):.1f} GiB (below {thresholds['lowFreeBytes'] / (1024**3):.0f} GiB threshold)",
                        "detail": {"free_bytes": free_after},
                    }
                )
        else:
            active.pop("low_free", None)

        # 5. Drop >= 10 GiB since preceding completed run
        prev_kib = prev_finish.get("free_kib_after") if prev_finish else None
        if isinstance(prev_kib, int):
            drop_bytes = (prev_kib - free_after_kib) * 1024
            if drop_bytes >= thresholds["freeDropBytes"]:
                new_alerts.append(
                    {
                        "key": "free_drop",
                        "message": f"Free space dropped {drop_bytes / (1024**3):.2f} GiB since prior run (now {free_after / (1024**3):.1f} GiB)",
                        "detail": {"drop_bytes": drop_bytes, "free_bytes": free_after},
                    }
                )

    # 6. Retained checkouts >= 3 GiB (or +1 GiB growth or blocker change), max 3 per run
    large_candidates: List[Dict[str, Any]] = []
    present_paths: Set[str] = set()
    for wt in run_record.get("retained_worktrees") or []:
        sz = wt.get("size_bytes") or 0
        path = wt["path"]
        present_paths.add(path)
        if sz < thresholds["largeCheckoutBytes"]:
            continue
        prev = notified_checkouts.get(path)
        norm_blockers = [
            re.sub(r"^dirty/untracked \(\d+ entries\)$", "dirty/untracked", str(b))
            for b in (wt.get("blockers") or [])
        ]
        blocker_sig = "|".join(sorted(set(norm_blockers)))
        should_flag = (
            prev is None
            or (sz - prev.get("size_bytes", 0)) >= thresholds["largeCheckoutGrowthBytes"]
            or prev.get("blocker_sig") != blocker_sig
        )
        if should_flag:
            large_candidates.append(
                {
                    "path": path,
                    "tool": wt.get("tool"),
                    "size_bytes": sz,
                    "titles": (wt.get("owners") or {}).get("titles") or [],
                    "blockers": wt.get("blockers") or [],
                    "blocker_sig": blocker_sig,
                }
            )
    # Prune vanished checkouts from alert state
    for old_path in list(notified_checkouts.keys()):
        if old_path not in present_paths:
            del notified_checkouts[old_path]
    large_candidates.sort(key=lambda x: x["size_bytes"], reverse=True)
    for item in large_candidates[: thresholds["maxLargeCheckoutAlerts"]]:
        notified_checkouts[item["path"]] = {
            "size_bytes": item["size_bytes"],
            "blocker_sig": item["blocker_sig"],
        }
        new_alerts.append(
            {
                "key": f"large_checkout:{item['path']}",
                "message": (
                    f"Large retained checkout ({item['size_bytes'] / (1024**3):.2f} GiB): "
                    f"{item['path']} — blockers: {', '.join(item['blockers']) or 'none'}"
                ),
                "detail": item,
            }
        )

    # 7. Recovery growth >= 1 GiB
    rec_bytes = run_record.get("inventory", {}).get("recovery_total_bytes")
    if isinstance(rec_bytes, int):
        last_rec = new_state.get("last_recovery_bytes")
        if last_rec is None:
            new_state["last_recovery_bytes"] = rec_bytes
        elif (rec_bytes - last_rec) >= thresholds["recoveryGrowthBytes"]:
            new_alerts.append(
                {
                    "key": "recovery_growth",
                    "message": f"Recovery folders grew by {(rec_bytes - last_rec) / (1024**3):.2f} GiB (now {rec_bytes / (1024**3):.2f} GiB)",
                    "detail": {"recovery_bytes": rec_bytes},
                }
            )
            new_state["last_recovery_bytes"] = rec_bytes

    # 8. Orphaned simulator assets
    orphans = run_record.get("inventory", {}).get("orphaned_simulator_assets") or []
    if orphans:
        fp = hashlib.sha256(json.dumps([o["path"] for o in orphans]).encode()).hexdigest()[:16]
        emit_once(
            "orphaned_simulator_assets",
            fp,
            f"Orphaned SIP-restricted Simulator runtime asset(s): {len(orphans)}",
            orphans,
        )
    else:
        active.pop("orphaned_simulator_assets", None)

    # 9. Recurring scheduled tasks creating >= 2 worktrees
    sched_counts = new_state.setdefault("last_scheduled_counts", {})
    for task in run_record.get("inventory", {}).get("scheduled_worktree_tasks") or []:
        tid = task["task_id"]
        rcount = task.get("run_count") or 0
        prev_rc = sched_counts.get(tid)
        if prev_rc is None:
            sched_counts[tid] = rcount
        elif (rcount - prev_rc) >= thresholds["scheduledTaskNewWorktrees"]:
            new_alerts.append(
                {
                    "key": f"scheduled_task_churn:{tid}",
                    "message": (
                        f"Scheduled task '{task.get('title')}' ran {rcount - prev_rc} new worktree run(s) "
                        f"(next: {task.get('next_run_at')})"
                    ),
                    "detail": task,
                }
            )
            sched_counts[tid] = rcount

    return new_alerts, new_state


def filter_notifiable_alerts(
    alerts: List[Dict[str, Any]],
    t3_notif: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Filter alerts by optional notifications.t3.alertKeys allowlist."""
    allowed = t3_notif.get("alertKeys")
    if allowed is None:
        return alerts
    allowed_set = {str(k) for k in allowed}
    return [a for a in alerts if str(a.get("key", "")).split(":", 1)[0] in allowed_set]


def notify_t3_thread(
    config: Dict[str, Any],
    run_record: Dict[str, Any],
    alerts: List[Dict[str, Any]],
    env: Dict[str, str],
) -> Tuple[bool, str]:
    t3_notif = (config.get("notifications") or {}).get("t3") or {}
    if not t3_notif.get("enabled"):
        return False, "t3 notification disabled"
    t3_bin = expand(t3_notif.get("bin", "~/.t3/bin/t3"))
    mode = t3_notif.get("mode", "send")
    if not t3_bin.exists():
        return False, f"t3 binary missing ({t3_bin})"

    free_after = run_record.get("free_kib_after")
    free_str = f"{free_after / 1048576:.2f} GiB" if isinstance(free_after, int) else "unknown"
    bullet_lines = "\n".join(f"- [{a['key']}] {a['message']}" for a in alerts)
    payload = (
        f"[Automated disk-cleanup script alert on {run_record.get('host')}]\n\n"
        f"Run `{run_record.get('run_id')}` finished with {len(alerts)} actionable alert(s). "
        f"Free space: {free_str}. Removed: {len(run_record.get('removed') or [])} item(s).\n\n"
        f"{bullet_lines}\n\n"
        f"Inspect `{config.get('recordPath', '~/.config/disk-cleanup/runs.jsonl')}` for full run metadata. "
        f"Investigate or explain the next safe step for the user, and leave this thread unsettled so it stays visible."
    )
    if mode == "start":
        project_id = t3_notif.get("projectId")
        if not project_id:
            return False, "t3 notification mode=start requires projectId"
        title = t3_notif.get("title") or f"Disk cleanup alert ({run_record.get('host')})"
        cmd = [str(t3_bin), "thread", "start", "--title", title, str(project_id), payload]
    else:
        thread_id = t3_notif.get("threadId")
        if not thread_id:
            return False, "t3 threadId missing"
        cmd = [str(t3_bin), "thread", "send", str(thread_id), payload]
    rc, _, err = run_cmd(cmd, timeout=60, env=env)
    if rc != 0:
        return False, f"t3 thread {mode} failed (rc={rc}): {err.strip()[:160]}"
    return True, "sent"


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------


def execute_run(config_path: Path, apply: bool, notify: bool) -> Dict[str, Any]:
    if config_path.is_symlink() or not config_path.is_file():
        raise ValueError(f"Config must be a regular non-symlink file: {config_path}")
    if os.lstat(config_path).st_uid != os.getuid():
        raise ValueError("Config file owner UID mismatch")
    config = json.loads(config_path.read_text(encoding="utf-8"))

    limits = {**DEFAULT_LIMITS, **(config.get("limits") or {})}
    thresholds = {**DEFAULT_THRESHOLDS, **(config.get("thresholds") or {})}
    env = ensure_path_env(config.get("extraPathDirs"))
    record_path = expand(config.get("recordPath", "~/.config/disk-cleanup/runs.jsonl"))
    alert_state_path = expand(config.get("alertStatePath", "~/.config/disk-cleanup/alert-state.json"))
    volume = config.get("volume", "/System/Volumes/Data")
    lock_path = config_path.parent / "disk-cleanup.lock"

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = lock_path.open("a", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            skip = {
                "run_id": f"{now_stamp()}-script",
                "event": "skipped",
                "timestamp": now_iso(),
                "host": socket.gethostname(),
                "mode": "script-apply" if apply else "script-inspect",
                "reason": "overlap_lock_held",
            }
            append_jsonl_private(record_path, skip)
            return skip

        run_id = f"{now_stamp()}-script"
        current_host = socket.gethostname()
        expected_host = config.get("host")
        prev_finish = read_last_finish_record(record_path)
        free_before_kib, total_kib = df_volume_kib(volume)
        swap_before = read_swap_usage()

        start_rec = {
            "run_id": run_id,
            "event": "start",
            "started_at": now_iso(),
            "host": current_host,
            "mode": "script-apply" if apply else "script-inspect",
            "free_kib_before": free_before_kib,
            "swap_before": swap_before,
        }
        append_jsonl_private(record_path, start_rec)

        blockers: List[str] = []
        failures: List[Dict[str, Any]] = []
        removed: List[Dict[str, Any]] = []
        retained_worktrees: List[Dict[str, Any]] = []
        eligible_preview: List[Dict[str, Any]] = []

        # Strict hostname safety gate: stop before any mutation if host mismatches.
        if expected_host != current_host:
            blockers.append(f"hostname mismatch: config expects {expected_host}, running on {current_host}")
            effective_apply = False
        else:
            effective_apply = apply

        # Load SQLite states read-only
        t3_cfg = config.get("t3") or {}
        codex_cfg = config.get("codex") or {}
        t3_state, t3_db_err = (
            load_t3_state(expand(t3_cfg["dbPath"]))
            if t3_cfg.get("enabled", True) and t3_cfg.get("dbPath")
            else (None, None)
        )
        codex_state, codex_db_err = (
            load_codex_state(expand(codex_cfg["dbPath"]))
            if codex_cfg.get("enabled", True) and codex_cfg.get("dbPath")
            else (None, None)
        )
        if t3_db_err:
            blockers.append(t3_db_err)
        if codex_db_err:
            blockers.append(codex_db_err)

        check_failures: List[Dict[str, Any]] = []
        ok_procs, procs = get_running_processes(check_failures)
        if not ok_procs:
            blockers.append("failed to enumerate running processes")
            effective_apply = False

        # 1. T3 worktrees
        t3_non_git: List[Dict[str, str]] = []
        if t3_cfg.get("enabled", True) and t3_cfg.get("worktreesRoot") and t3_db_err is None:
            t3_root = expand(t3_cfg["worktreesRoot"])
            t3_dirs, t3_non_git = discover_checkout_dirs([t3_root])
            t3_recov = expand(t3_cfg.get("recoveryRoot", "~/.t3/worktree-recovery"))
            for wt in t3_dirs:
                res = inspect_and_retire_worktree(
                    wt, "t3", config, limits, t3_state, codex_state, t3_recov, effective_apply, env
                )
                if res["status"] == "removed":
                    removed.append(res)
                elif res["status"] == "failed":
                    failures.append(res)
                    if not res.get("absent"):
                        retained_worktrees.append(res)
                elif res["status"] == "eligible":
                    eligible_preview.append(res)
                    retained_worktrees.append(res)
                else:
                    retained_worktrees.append(res)

        # 2. Codex worktrees (managed + configured automation worktree globs)
        codex_non_git: List[Dict[str, str]] = []
        if codex_cfg.get("enabled", True) and codex_db_err is None:
            cx_roots = [expand(r) for r in codex_cfg.get("worktreesRoots") or []]
            for pat in codex_cfg.get("automationWorktreeRoots") or []:
                for match in sorted(glob.glob(os.path.expanduser(pat))):
                    mp = Path(match)
                    if mp.is_dir() and not mp.is_symlink():
                        cx_roots.append(mp)
            cx_dirs, codex_non_git = discover_checkout_dirs(cx_roots)
            cx_recov = expand(codex_cfg.get("recoveryRoot", "~/.codex/worktree-recovery"))
            for wt in cx_dirs:
                res = inspect_and_retire_worktree(
                    wt, "codex", config, limits, t3_state, codex_state, cx_recov, effective_apply, env
                )
                if res["status"] == "removed":
                    removed.append(res)
                elif res["status"] == "failed":
                    failures.append(res)
                    if not res.get("absent"):
                        retained_worktrees.append(res)
                elif res["status"] == "eligible":
                    eligible_preview.append(res)
                    retained_worktrees.append(res)
                else:
                    retained_worktrees.append(res)

        # 3. Temporary XCTest attachments
        ta_res = run_test_attachments(config, effective_apply, env)
        if ta_res.get("status") == "blocker":
            blockers.append(f"test_attachments: {ta_res.get('error')}")
        elif ta_res.get("status") == "failed":
            failures.append({"category": "test_attachments", **ta_res})
        elif ta_res.get("removed", 0) > 0:
            removed.append({"category": "test_attachments", **ta_res})

        # 4. Package stores (pnpm + npm)
        pnpm_res = run_pnpm_store(config, procs, effective_apply, env, limits["duTimeoutSeconds"])
        if pnpm_res.get("status") == "failed":
            failures.append({"category": "pnpm", **pnpm_res})
        elif pnpm_res.get("pruned"):
            removed.append({"category": "pnpm", **pnpm_res})

        npm_res = run_npm_cache(config, procs, effective_apply, env, limits["duTimeoutSeconds"])
        if npm_res.get("status") == "failed":
            failures.append({"category": "npm", **npm_res})
        elif npm_res.get("cleaned"):
            removed.append({"category": "npm", **npm_res})
        elif npm_res.get("status") == "eligible_for_clean":
            eligible_preview.append({"category": "npm", **npm_res})

        # 5. Agent scratch folders under ~/.cache
        agent_cache_res = run_agent_cache_folders(config, limits, effective_apply)
        for item in agent_cache_res:
            if item["status"] == "removed":
                removed.append({"category": "agent_cache_folder", **item})
            elif item["status"] == "failed":
                failures.append({"category": "agent_cache_folder", **item})
            elif item["status"] == "eligible":
                eligible_preview.append({"category": "agent_cache_folder", **item})

        # 6. Safe regenerable caches (>7d)
        codex_intermediates = run_codex_intermediates(config, limits, procs, effective_apply, check_failures)
        for cat, items in (
            ("codex_visualization_intermediates", codex_intermediates),
            ("project_registered_cache", run_project_registered_caches(config, limits, procs, effective_apply, check_failures)),
            ("xcodebuildmcp_intermediates", run_xcodebuildmcp_intermediates(config, limits, procs, effective_apply, check_failures)),
            ("node_compile_cache", run_node_compile_cache(config, limits, effective_apply)),
            ("safe_cache_subdir", run_safe_cache_subdirs(config, limits, procs, effective_apply)),
        ):
            for item in items:
                if item["status"] == "removed":
                    removed.append({"category": cat, **item})
                elif item["status"] == "failed":
                    failures.append({"category": cat, **item})
                elif item["status"] == "eligible":
                    eligible_preview.append({"category": cat, **item})

        # 7. Remaining read-only inventory (reuse per-worktree sizes where possible!)
        du_t = limits["duTimeoutSeconds"]
        projects_root = expand(config["projectsRoot"]) if config.get("projectsRoot") else None
        recovery_dirs = [
            expand(t3_cfg.get("recoveryRoot", "~/.t3/worktree-recovery")),
            expand(codex_cfg.get("recoveryRoot", "~/.codex/worktree-recovery")),
            expand(config.get("recoveryRoot", "~/.config/disk-cleanup/recovery")),
        ]
        recovery_sizes: Dict[str, int] = {}
        for rd in recovery_dirs:
            k = du_kib(rd, timeout=du_t)
            if k is not None:
                recovery_sizes[str(rd)] = k * 1024

        extra_inventory: Dict[str, Optional[int]] = {}
        for extra_p in config.get("inventoryRoots", []):
            ep = expand(extra_p)
            k = du_kib(ep, timeout=du_t)
            extra_inventory[str(ep)] = k * 1024 if k is not None else None

        caches_kib = du_kib(Path.home() / "Library/Caches", timeout=du_t)
        t3_total_bytes = sum(
            (w.get("size_bytes") or 0) for w in retained_worktrees if w.get("tool") == "t3"
        )
        codex_total_bytes = sum(
            (w.get("size_bytes") or 0) for w in retained_worktrees if w.get("tool") == "codex"
        )
        claude_subagents = inventory_claude_subagent_worktrees(projects_root, du_t)
        orphaned_sim = inventory_orphaned_simulator_assets(du_t)

        free_after_kib, _ = df_volume_kib(volume)
        swap_after = read_swap_usage()
        snapshots = read_local_snapshots(volume)
        apfs_vm = read_apfs_vm_consumed()

        # Verified reclaimed bytes: sum positive per-item df deltas only when items were removed
        reclaimed_deltas = [
            item["df_delta_bytes"]
            for item in removed
            if isinstance(item.get("df_delta_bytes"), int) and item["df_delta_bytes"] > 0
        ]
        verified_reclaimed = sum(reclaimed_deltas) if removed else 0

        finish_rec: Dict[str, Any] = {
            "run_id": run_id,
            "event": "finish",
            "finished_at": now_iso(),
            "host": current_host,
            "mode": "script-apply" if apply else "script-inspect",
            "volume": volume,
            "total_kib": total_kib,
            "free_kib_before": free_before_kib,
            "free_kib_after": free_after_kib,
            "net_free_delta_bytes": (
                (free_after_kib - free_before_kib) * 1024
                if (free_before_kib is not None and free_after_kib is not None)
                else None
            ),
            "swap_after": swap_after,
            "apfs_vm_consumed": apfs_vm,
            "local_snapshot_count": len(snapshots) if snapshots is not None else None,
            "removed": removed,
            "eligible_preview": eligible_preview if not apply else [],
            "verified_reclaimed_bytes": verified_reclaimed,
            "test_attachments": ta_res,
            "pnpm": pnpm_res,
            "npm": npm_res,
            "retained_worktree_count": len(retained_worktrees),
            "retained_worktrees": [
                {
                    "path": w["path"],
                    "tool": w["tool"],
                    "size_bytes": w.get("size_bytes"),
                    "blockers": w.get("blockers"),
                    "owners": w.get("owners"),
                }
                for w in retained_worktrees
            ],
            "non_git_leftovers": t3_non_git + codex_non_git,
            "inventory": {
                "t3_worktrees_bytes": t3_total_bytes,
                "codex_worktrees_bytes": codex_total_bytes,
                "library_caches_bytes": caches_kib * 1024 if caches_kib is not None else None,
                "recovery_sizes": recovery_sizes,
                "recovery_total_bytes": sum(recovery_sizes.values()),
                "extra_roots": extra_inventory,
                "codex_intermediates_retained": [i for i in codex_intermediates if i["status"] == "retained"],
                "claude_subagent_worktrees": claude_subagents,
                "orphaned_simulator_assets": orphaned_sim,
                "scheduled_worktree_tasks": (t3_state or {}).get("scheduled_worktree_tasks", []),
            },
            "blockers": blockers,
            "failures": failures,
            "alerts_triggered": [],
            "notified": False,
        }

        if check_failures:
            finish_rec["process_check_failures"] = check_failures

        alert_state = load_alert_state(alert_state_path)
        new_alerts, next_alert_state = evaluate_alerts(finish_rec, prev_finish, alert_state, thresholds)
        finish_rec["alerts_triggered"] = [a["message"] for a in new_alerts]

        if notify:
            t3_notif = (config.get("notifications") or {}).get("t3") or {}
            notifiable = filter_notifiable_alerts(new_alerts, t3_notif)
            if notifiable:
                sent, detail = notify_t3_thread(config, finish_rec, notifiable, env)
                finish_rec["notified"] = sent
                finish_rec["notify_detail"] = detail
                if sent:
                    write_json_private(alert_state_path, next_alert_state)
            else:
                # Persist cleared or log-only alert buckets without waking T3
                write_json_private(alert_state_path, next_alert_state)

        append_jsonl_private(record_path, finish_rec)
        return finish_rec
    finally:
        fcntl.flock(lock_fh, fcntl.LOCK_UN)
        lock_fh.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Path to private host config.json")
    parser.add_argument("--apply", action="store_true", help="Perform verified removals (default: read-only inspect)")
    parser.add_argument("--notify", action="store_true", help="Send T3 thread alert on newly actionable findings")
    parser.add_argument("--quiet", action="store_true", help="Print a one-line summary instead of full JSON")
    args = parser.parse_args()

    result = execute_run(args.config, apply=args.apply, notify=args.notify)
    if args.quiet:
        free_kib = result.get("free_kib_after")
        free_str = f"{free_kib / 1048576:.2f} GiB" if isinstance(free_kib, int) else "unknown"
        print(
            f"{result.get('run_id')} mode={result.get('mode')} free={free_str} "
            f"removed={len(result.get('removed') or [])} alerts={len(result.get('alerts_triggered') or [])} "
            f"notified={result.get('notified')}"
        )
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
