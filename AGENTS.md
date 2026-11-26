# macOS E2E Toolkit

Background, focus-safe E2E testing harness (`macos-e2e`) and `macos-swift-e2e` agent skill for macOS desktop apps.

## Documents

Read relevant documents before changing behavior:

| Document | Contents |
|---|---|
| [SKILL.md](SKILL.md) | `macos-swift-e2e` skill: setup, modes, red lines, app-side contract, test API, anti-false-pass gates, CUA audit metacognition, and failure playbook. |
| [references/cua-audit-guide.md](references/cua-audit-guide.md) | Deep `cua-driver` observation economics, window taxonomy, `audit-call` / `audit-aggregate` fan-out. |
| [references/app-integration-swift.md](references/app-integration-swift.md) | Minimal Swift/AppKit integration snippet for background `--e2e-testing` windows. |

## Verification

```bash
pytest -q selftest/test_harness_hardening.py
macos-e2e doctor
```
