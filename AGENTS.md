# macOS E2E Toolkit

Shared background, focus-safe E2E harness (`macos-e2e`) and `macos-swift-e2e` skill for macOS desktop apps.

- **Remote**: `ssh://git@forgejo.caozc.top:2222/Max/macos-e2e-toolkit.git` (private Forgejo)
- **Canonical path**: `~/Codes/macos-e2e-toolkit` (with `~/.macos-e2e-toolkit` compatibility symlink for existing projects and `.venv`)

## Documents

Read relevant documents before changing behavior:

| Document | Contents |
|---|---|
| [SKILL.md](SKILL.md) | `macos-swift-e2e` skill: modes, red lines, app-side contract, test API, anti-false-pass gates, CUA audit metacognition, and failure playbook. |
| [CUA_DRIVER_APP_AUDIT_GUIDE.md](~/.config/agentsync/docs/CUA_DRIVER_APP_AUDIT_GUIDE.md) | Deep `cua-driver` observation economics, window taxonomy, `cua-call.sh`/`aggregate.py` fan-out. |
| [MACOS_APP_DEVELOPMENT_GUIDE.md](~/.config/agentsync/docs/MACOS_APP_DEVELOPMENT_GUIDE.md) | Shared macOS app standards and CUA capability vs harness-policy boundaries. |

## Verification

```bash
~/.macos-e2e-toolkit/.venv/bin/pytest -q selftest/test_harness_hardening.py
macos-e2e doctor
```
