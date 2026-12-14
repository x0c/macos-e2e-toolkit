"""Unit tests for receipt inspection, relaunch tracking, and delivery receipt gating."""

from __future__ import annotations

import json
import plistlib
from pathlib import Path

from macos_e2e_harness.receipt import executable_sha256, inspect_app_bundle, verify_receipt


def _make_fake_app(tmp_path: Path, body: bytes = b"#!/bin/sh\necho ok\n") -> Path:
    app = tmp_path / "Build" / "Release" / "Sample.app"
    macos = app / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    exe = macos / "Sample"
    exe.write_bytes(body)
    exe.chmod(0o755)
    with (app / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump(
            {
                "CFBundleIdentifier": "com.example.Sample",
                "CFBundleExecutable": "Sample",
                "CFBundleShortVersionString": "1.2.3",
                "CFBundleVersion": "42",
            },
            handle,
        )
    return app


def test_verify_receipt_passes_when_sha_guarded_relaunch_and_oslog_match(tmp_path: Path) -> None:
    app = _make_fake_app(tmp_path)
    info = inspect_app_bundle(app)
    assert info["bundle_id"] == "com.example.Sample"
    assert info["short_version"] == "1.2.3"
    assert info["build_configuration"] == "Release"
    assert info["executable_sha256"] == executable_sha256(app)

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "run_id": "20261214T163000",
                "status": "completed",
                "tests_failed": 0,
                "context": {
                    "executable_sha256": info["executable_sha256"],
                    "guarded_calls": 12,
                    "relaunch_count": 2,
                    "codesign_authority": "Developer ID Application: Example (TEAM123)",
                    "oslog_issues": [],
                },
            }
        ),
        encoding="utf-8",
    )

    ok, report = verify_receipt(
        app_path=app,
        manifest_path=manifest,
        require_relaunch=True,
        require_signed=True,
        max_oslog_issues=0,
    )
    assert ok, report


def test_verify_receipt_rejects_stale_binary_or_missing_relaunch_or_oslog_faults(tmp_path: Path) -> None:
    app = _make_fake_app(tmp_path, b"binary-v1")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "run_id": "20261214T163000",
                "status": "completed",
                "tests_failed": 0,
                "context": {
                    "executable_sha256": executable_sha256(app),
                    "guarded_calls": 0,
                    "relaunch_count": 0,
                    "codesign_authority": "adhoc",
                    "oslog_issues": [{"kind": "keychain_error", "line": "CSSMERR_DL_INVALID_UNIQUE_INDEX_DATA"}],
                },
            }
        ),
        encoding="utf-8",
    )

    # Rebuild the binary so SHA-256 drifts
    (app / "Contents" / "MacOS" / "Sample").write_bytes(b"binary-v2")

    ok, report = verify_receipt(
        app_path=app,
        manifest_path=manifest,
        require_relaunch=True,
        require_signed=True,
        max_oslog_issues=0,
    )
    assert not ok
    failed = {c["check"] for c in report["checks"] if not c["ok"]}
    assert failed == {
        "executable_sha256_match",
        "guarded_interaction",
        "cold_relaunch_verified",
        "signed_release_artifact",
        "oslog_issues_within_limit",
    }
