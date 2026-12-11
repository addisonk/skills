#!/usr/bin/env python3
"""Generate and optionally load a macOS launchd LaunchAgent for disk_cleanup.py."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from typing import Any, Dict, List


DEFAULT_LABEL = "com.disk-cleanup.runner"


def build_plist(
    label: str,
    script_path: Path,
    config_path: Path,
    interval_seconds: int,
    apply: bool,
    notify: bool,
    python_bin: str,
    log_dir: Path,
    home_dir: Path,
    run_at_load: bool = False,
) -> Dict[str, Any]:
    program_args: List[str] = [
        python_bin,
        str(script_path),
        "--config",
        str(config_path),
        "--quiet",
    ]
    if apply:
        program_args.append("--apply")
    if notify:
        program_args.append("--notify")

    path_entries = [
        str(home_dir / ".local/bin"),
        str(home_dir / ".t3/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]

    return {
        "Label": label,
        "ProgramArguments": program_args,
        "StartInterval": interval_seconds,
        "RunAtLoad": run_at_load,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "WorkingDirectory": str(home_dir),
        "StandardOutPath": str(log_dir / "launchd.out.log"),
        "StandardErrorPath": str(log_dir / "launchd.err.log"),
        "EnvironmentVariables": {
            "HOME": str(home_dir),
            "PATH": ":".join(path_entries),
        },
    }


def load_agent(plist_path: Path, label: str) -> None:
    uid = os.getuid()
    domain = f"gui/{uid}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True, text=True)
    res = subprocess.run(["launchctl", "bootstrap", domain, str(plist_path)], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed (rc={res.returncode}): {res.stderr.strip()}")


def unload_agent(label: str) -> None:
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True, text=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Absolute path to private host config.json")
    parser.add_argument(
        "--script",
        type=Path,
        default=Path(__file__).resolve().parent / "disk_cleanup.py",
        help="Path to disk_cleanup.py",
    )
    parser.add_argument("--label", default=DEFAULT_LABEL, help="LaunchAgent label")
    parser.add_argument("--interval", type=int, default=1800, help="Run interval in seconds (default 1800)")
    parser.add_argument("--python", default=sys.executable, help="Python executable path")
    parser.add_argument("--plist", type=Path, default=None, help="Override plist destination path")
    parser.add_argument("--no-apply", action="store_true", help="Run in read-only inspect mode")
    parser.add_argument("--no-notify", action="store_true", help="Disable alert notifications")
    parser.add_argument("--run-at-load", action="store_true", help="Run once immediately upon launchd load")
    parser.add_argument("--load", action="store_true", help="Bootstrap the LaunchAgent with launchctl")
    parser.add_argument("--unload", action="store_true", help="Bootout the LaunchAgent and exit")
    args = parser.parse_args()

    if args.unload:
        unload_agent(args.label)
        print(f"Unloaded {args.label}")
        return 0

    if args.interval < 60:
        raise ValueError("Interval must be at least 60 seconds")

    home = Path.home()
    config_path = Path(os.path.abspath(os.path.expanduser(str(args.config))))
    script_path = Path(os.path.abspath(os.path.expanduser(str(args.script))))
    if not config_path.is_file():
        raise ValueError(f"Config file not found: {config_path}")
    if not script_path.is_file():
        raise ValueError(f"Runner script not found: {script_path}")

    log_dir = config_path.parent
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_path = args.plist or (home / "Library/LaunchAgents" / f"{args.label}.plist")
    plist_path.parent.mkdir(parents=True, exist_ok=True)

    plist_data = build_plist(
        label=args.label,
        script_path=script_path,
        config_path=config_path,
        interval_seconds=args.interval,
        apply=not args.no_apply,
        notify=not args.no_notify,
        python_bin=args.python,
        log_dir=log_dir,
        home_dir=home,
        run_at_load=args.run_at_load,
    )
    tmp = plist_path.with_name("." + plist_path.name + ".tmp")
    tmp.write_bytes(plistlib.dumps(plist_data))
    os.chmod(tmp, 0o600)
    tmp.replace(plist_path)

    if args.load:
        load_agent(plist_path, args.label)
        print(f"Installed and loaded {args.label} at {plist_path}")
    else:
        print(f"Wrote {plist_path} (pass --load to activate)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
