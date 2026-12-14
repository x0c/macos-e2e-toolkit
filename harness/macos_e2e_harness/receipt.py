"""Artifact inspection, process OSLog issue collection, and delivery receipt verification."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Sequence


def executable_path_of(app_path: Path) -> Path | None:
    macos_dir = app_path / "Contents" / "MacOS"
    info = app_path / "Contents" / "Info.plist"
    exe_name = None
    if info.exists():
        try:
            with info.open("rb") as handle:
                exe_name = plistlib.load(handle).get("CFBundleExecutable")
        except Exception:  # noqa: BLE001
            exe_name = None

    candidates: list[Path] = []
    if exe_name:
        candidates.append(macos_dir / str(exe_name))
    candidates.append(macos_dir / app_path.stem)

    exe = next((p for p in candidates if p.is_file()), None)
    if exe is None and macos_dir.is_dir():
        executables = [p for p in macos_dir.iterdir() if p.is_file() and os.access(p, os.X_OK)]
        if len(executables) == 1:
            exe = executables[0]
    return exe if exe and exe.is_file() else None


def executable_sha256(app_path: Path) -> str | None:
    exe = executable_path_of(app_path)
    if exe is None:
        return None
    return hashlib.sha256(exe.read_bytes()).hexdigest()


def inspect_app_bundle(app_path: Path) -> dict[str, Any]:
    """Capture signing authority, entitlements, version, configuration, and binary SHA-256."""
    resolved = Path(app_path).resolve()
    info_path = resolved / "Contents" / "Info.plist"
    plist: dict[str, Any] = {}
    if info_path.exists():
        try:
            with info_path.open("rb") as handle:
                plist = plistlib.load(handle)
        except Exception:  # noqa: BLE001
            plist = {}

    authority = None
    team_id = None
    signature_flags = None
    try:
        proc = subprocess.run(
            ["codesign", "-dvv", str(resolved)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
        for line in combined.splitlines():
            if line.startswith("Authority=") and authority is None:
                authority = line.split("=", 1)[1].strip()
            elif line.startswith("Signature=adhoc") and authority is None:
                authority = "adhoc"
            elif line.startswith("TeamIdentifier="):
                val = line.split("=", 1)[1].strip()
                if val and val != "not set":
                    team_id = val
            elif line.startswith("CodeDirectory "):
                signature_flags = line.strip()
    except Exception:  # noqa: BLE001
        pass

    entitlement_keys: list[str] = []
    try:
        proc = subprocess.run(
            ["codesign", "-d", "--entitlements", "-", "--xml", str(resolved)],
            capture_output=True,
            timeout=10,
        )
        raw = proc.stdout
        xml_start = raw.find(b"<?xml")
        if xml_start != -1:
            parsed = plistlib.loads(raw[xml_start:])
            if isinstance(parsed, dict):
                entitlement_keys = sorted(str(k) for k in parsed.keys())
    except Exception:  # noqa: BLE001
        pass

    path_parts = {p.lower() for p in resolved.parts}
    if "release" in path_parts or str(resolved).startswith("/Applications/"):
        build_config = "Release"
    elif "debug" in path_parts:
        build_config = "Debug"
    else:
        build_config = "Release" if (authority and authority != "adhoc") else "Unknown"

    return {
        "app_path": str(resolved),
        "bundle_id": plist.get("CFBundleIdentifier"),
        "short_version": plist.get("CFBundleShortVersionString"),
        "bundle_version": plist.get("CFBundleVersion"),
        "executable_sha256": executable_sha256(resolved),
        "codesign_authority": authority,
        "team_identifier": team_id,
        "entitlement_keys": entitlement_keys,
        "build_configuration": build_config,
        "signature_flags": signature_flags,
    }


_OSLOG_ISSUE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("keychain_error", re.compile(r"CSSMERR_|errSec[A-Za-z0-9]+|Keychain (?:write|read|recovery) failed", re.IGNORECASE)),
    ("runtime_fault", re.compile(r"com\.apple\.runtime-issues|\bF\s+[^\s]+\[\d+:", re.IGNORECASE)),
    ("crash_or_fatal", re.compile(r"NSUncaughtException|EXC_BAD_ACCESS|Fatal error:|Assertion failure", re.IGNORECASE)),
]


def collect_oslog_issues(
    pids: Sequence[int],
    start_time: str | None = None,
    *,
    max_entries: int = 40,
) -> list[dict[str, str]]:
    """Query macOS Unified Logging for high-signal security/Keychain errors and runtime faults."""
    unique_pids = sorted({int(p) for p in pids if p})
    if not unique_pids:
        return []
    predicate = " OR ".join(f"processID == {p}" for p in unique_pids)
    cmd = ["/usr/bin/log", "show", "--predicate", predicate, "--style", "compact"]
    if start_time:
        cmd.extend(["--start", start_time])
    else:
        cmd.extend(["--last", "5m"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except Exception:  # noqa: BLE001
        return []
    if proc.returncode != 0:
        return []

    issues: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("Timestamp"):
            continue
        for kind, pattern in _OSLOG_ISSUE_PATTERNS:
            if pattern.search(line):
                # Strip timestamp prefix for deduplication while keeping the full line bounded.
                dedup_key = f"{kind}:{line[24:180]}"
                if dedup_key in seen:
                    break
                seen.add(dedup_key)
                issues.append({"kind": kind, "line": line[:400]})
                break
        if len(issues) >= max_entries:
            break
    return issues


def verify_receipt(
    *,
    app_path: Path,
    manifest_path: Path,
    require_relaunch: bool = False,
    require_signed: bool = False,
    max_oslog_issues: int | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify that the exact .app binary matches a passing, guarded E2E manifest."""
    checks: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    resolved_app = Path(app_path).resolve()
    resolved_manifest = Path(manifest_path).resolve()

    if not resolved_app.exists():
        record("app_exists", False, f"app bundle missing: {resolved_app}")
        return False, {"ok": False, "checks": checks}
    if not resolved_manifest.exists():
        record("manifest_exists", False, f"manifest missing: {resolved_manifest}")
        return False, {"ok": False, "checks": checks}

    manifest = json.loads(resolved_manifest.read_text(encoding="utf-8"))
    ctx = manifest.get("context") or {}
    actual_bundle = inspect_app_bundle(resolved_app)

    status = manifest.get("status")
    tests_failed = int(manifest.get("tests_failed", 1))
    record("suite_passed", status == "completed" and tests_failed == 0, f"status={status} tests_failed={tests_failed}")

    manifest_sha = ctx.get("executable_sha256")
    actual_sha = actual_bundle.get("executable_sha256")
    record(
        "executable_sha256_match",
        bool(actual_sha) and manifest_sha == actual_sha,
        f"manifest={str(manifest_sha)[:12]} actual={str(actual_sha)[:12]}",
    )

    guarded_calls = int(ctx.get("guarded_calls", 0))
    record("guarded_interaction", guarded_calls > 0, f"guarded_calls={guarded_calls}")

    relaunch_count = int(ctx.get("relaunch_count", 0))
    if require_relaunch:
        record("cold_relaunch_verified", relaunch_count >= 1, f"relaunch_count={relaunch_count}")

    authority = str(ctx.get("codesign_authority") or actual_bundle.get("codesign_authority") or "")
    if require_signed:
        signed_ok = authority.startswith("Developer ID") or authority.startswith("Apple Distribution")
        record("signed_release_artifact", signed_ok, f"authority={authority or 'unsigned/adhoc'}")

    oslog_issues = ctx.get("oslog_issues") or []
    if max_oslog_issues is not None:
        record(
            "oslog_issues_within_limit",
            len(oslog_issues) <= max_oslog_issues,
            f"count={len(oslog_issues)} max={max_oslog_issues}",
        )

    ok = all(item["ok"] for item in checks)
    return ok, {
        "ok": ok,
        "app_path": str(resolved_app),
        "manifest_path": str(resolved_manifest),
        "run_id": manifest.get("run_id"),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "executable_sha256": actual_sha,
        "relaunch_count": relaunch_count,
        "guarded_calls": guarded_calls,
        "oslog_issue_count": len(oslog_issues),
        "checks": checks,
    }
