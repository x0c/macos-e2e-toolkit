---
name: macos-swift-e2e
description: Test, audit, and regress macOS desktop apps in the background using cua-driver and macos-e2e without moving the cursor or changing the frontmost app, via AX actions, window-only capture, and pixel baselines. Use to write, run, or debug desktop E2E suites, reproduce UI bugs hands-off, verify UI/accessibility changes, or run background CUA app audits (桌面程序 E2E、给功能写 E2E、复现 UI bug、改完回归、CUA 应用审计); for a plain screenshot use macos-window-screenshot, and for generic non-test GUI operation use cua-driver.
---

# macOS Desktop E2E & CUA Audit (background, focus-safe)

The app launches behind whatever the owner is using, is driven through AX or
window-local pixels, and every call is bracketed by a cursor + frontmost-pid
guard. A frontmost change always fails; cursor drift fails only for calls that
can deliver pointer events (so the owner may keep using the mouse).

Harness: `~/Codes/macos-e2e-toolkit/harness` (symlinked at `~/.macos-e2e-toolkit`), venv `~/.macos-e2e-toolkit/.venv`.
`macos-e2e` is on PATH (a symlink to the toolkit CLI); `cua-driver` too.
Worked example: `~/Codes/macos-e2e-toolkit/selftest/example_test_smoke_flow.py`.
Deep CUA audit reference (cost tables, `cua-call.sh`, `aggregate.py`):
`~/.config/agentsync/docs/CUA_DRIVER_APP_AUDIT_GUIDE.md`.

## Choose the right mode and layer

| Goal | Mode | Why |
|---|---|---|
| Repeatable regression gate on one app | `macos-e2e run .` (pytest suite) | Isolated `--e2e-root`, `FocusGuard`, pixel baselines, `manifest.json` receipt |
| Quick bug repro or post-fix check | `macos-e2e do ...` or short `SafeDriver` script | Zero suite setup; attaches to running app or launches background instance |
| Exploratory UI / AX audit of live apps | Raw `cua-driver` background loop (read-only first) | Fast window classification, `run_script` AX sweeps, multi-app fan-out |

Keep layer claims strict: desktop E2E proves window lifecycle, AX semantics,
restart persistence, and rendered window pixels — not parser/model value-tree
fuzzing (keep that in XCTest/SwiftPM). Never let a lower-layer green stand in
for a GUI claim, nor a GUI smoke pass hide bypassed subsystems.

## Quickstart (one command)

```bash
macos-e2e run .                 # scaffolds Tests/E2E if missing, then runs it
```

It discovers the built `.app` (project root, `swift build` bin path, or
`xcodebuild` build settings) and its bundle id from Info.plist; an installed
`/Applications/<Product>.app` is the last resort. set `app_path`,
`bundle_id` or `"build": true` in `Tests/E2E/e2e.json` only when discovery is
not enough. Then replace the placeholder identifiers in
`Tests/E2E/test_app_smoke.py`. A missing baseline is created and reported as
`baseline_created`; the next run must report `match`. Run
`macos-e2e doctor` once if a permission or display problem is suspected.

## Quick action (no suite)

```bash
macos-e2e do --app com.x0c.NeatMark --app-path /Applications/NeatMark.app --text --shot /tmp/x.png
macos-e2e do --app NeatEditor --window-title "Settings" --labels --hotkey cmd+,
macos-e2e do --pid 1234 --press "Hide Sidebar" --shot /tmp/after.png
macos-e2e do --pid 1234 --menu "View/Zoom In" --key escape
```

`do` attaches to a running instance (matching bundle ID, localized app name, or PID, optionally scoped by `--window-id` or `--window-title`) or launches one in the background, performs an action (`--press`, `--hotkey`, `--key`, or `--menu`), prints the window's AX text (or `--labels` when inspecting icon/title fallbacks) and captures the window. Even if screenshot capture fails, `--text`/`--labels` output is still returned cleanly with `shot_error`. A launched instance is stopped on exit; a pre-existing one is left alone.

```python
from macos_e2e_harness.app_lifecycle import AppLifecycle
from macos_e2e_harness.safe_driver import SafeDriver
app = AppLifecycle(app_path="/Applications/NeatEditor.app", bundle_id="com.x0c.NeatEditor")
app.launch(); driver = SafeDriver(app, session="repro-1")
driver.hotkey(["cmd", "f"]); app.capture("/tmp/after.png")
print(driver.text()); app.stop()
```

## Red lines

1. Never move the physical cursor: no `CGWarpMouseCursorPosition`, no global
   coordinate click, no `move_cursor`, no desktop-scope input. `SafeDriver` and
   the transport ban those tools. Guard modes: `auto` (default) fails on
   frontmost change and on drift during a pointer call (such as `pixel_click`,
   `scroll`, or pointer steps inside `run_steps`); `all` fails on any drift
   (unattended runs); `frontmost` ignores drift; `off` needs
   `MACOS_E2E_UNSAFE=1`. One suite per bundle at a time: a second run fails
   fast with a lock error rather than corrupting the first.
2. Never activate the app under test. Launch only with `open -g -n -a`.
   Under `cua-driver 0.56.4`, background `press_key` (nav keys, `f1`-`f12`, or
   single printable ASCII), `hotkey`, `invoke_menu` (`path`), `scroll`, and
   `run_steps` are qualified and permitted with exact `pid`/`window_id`,
   `delivery_mode="background"`, and full cursor/frontmost guards. `bring_to_front`,
   `delivery_mode="foreground"`, `foreground_fallback=True`, desktop-scope targets,
   and dangerous/system hotkeys (`cmd+q`, `cmd+tab`, `cmd+shift+tab`, `cmd+h`,
   `cmd+m`, `cmd+space`, `ctrl+space`, `cmd+option+esc`, `cmd+ctrl+q`,
   `ctrl+arrows`, `cmd+shift+g`) remain strictly refused; a launch that leaves
   the app frontmost raises `FocusViolation`.
3. Never take a desktop or region screenshot. Only `window_id` capture
   (`screencapture -l`, occlusion-independent) reaches the app.
4. Never hardcode an `element_token`. Tokens are snapshot-scoped per session;
   locate by accessibility identifier, role/label, or a saved pixel template.
5. Never compare pixels across scales: `scale = screenshot_px / window_pt`
   (2.0 on Retina). Captures include the title bar.

## App-side contract (do this while writing the feature)

1. `.accessibilityIdentifier("module.component.action")` on every interactive
   view and every value a test asserts.
2. Under `--e2e-testing` (injected by the harness): disable animations; accept
   `--e2e-window-size WxH` before the first draw; redraw after state changes
   (`displayIfNeeded()` + `CATransaction.flush()`) or an occluded window keeps
   stale pixels.
3. Present the window without activation. A SwiftUI `WindowGroup` created by a
   background `open -g` produces no layer-0 window (`WindowNotFound`): own an
   AppKit `NSWindow` + `NSHostingView`, call `orderBack(nil)` (behind
   everything, still on the current Space) then `displayIfNeeded()`. When the
   view installs its own toolbar or titlebar accessories, the window needs
   `.fullSizeContentView`; without it the content starts below the
   titlebar+toolbar height and leaves an empty band (verified on NeatEditor).
4. Fix geometry: `.windowResizability(.contentSize)` or explicit min/max
   content size, so a run cannot fit the window to content.
5. Never ship e2e knobs or e2e defaults on production paths.
6. Accept a data-root override (`--e2e-root` / `--e2e-data-root`) before the
   store is built, so a run never reads or writes the owner's documents. The
   override must also cover the workspace state that gets restored on launch
   (last document, sidebar visibility, theme), or a full-window baseline is
   nondeterministic. If the app has no such override, mask the restored regions
   or compare chrome only, and say so.
7. Make appearance deterministic **and** selectable in `--e2e-testing`: default
   to `NSAppearance(named: .aqua)` so owner theme switches never flip light
   baselines (measured 0.99 diff), but accept an override (e.g.
   `--e2e-appearance dark|light`) whenever dark-mode rendering is tested — and
   assert rendered pixel luminance/mean rather than trusting the launch flag.
8. Expose real AX semantics, not just identifiers: every interactive control
   and list row needs both a readable label and a real action (`AXPress`/select),
   selection state must be readable via `AXSelected`/`AXValue` (not pixel
   highlight alone), and document windows must sync `window.title` to the
   active document.

## Test API (fixtures injected by `Tests/E2E/conftest.py`)

| Object | Verified surface |
|---|---|
| `app` | `.pid`, `.window` (`window_id`, `width`, `height`, `x`, `y`, `title`, `is_on_screen`), `.capture(path)`, `.stabilize()`, `.attach(pid=None, app=None, window_id=None)`, `.windows()`, `.select_window(...)`, `.reset_window()`, `.set_window_frame(w,h)` |
| `driver` | `.press(id=None, role="AXButton", label=None)`, `.locate(id=None, role=, label=)`, `.assert_value(id, equals=/contains=, timeout=5)`, `.wait_value(...)`, `.value(id)`, `.text(role=None, include_labels=True)`, `.labels(role=None)`, `.values(role)`, `.has_label(label)`, `.has_text(s)`, `.pixel_click(x_px, y_px)`, `.press_key(key, modifiers=None)`, `.hotkey(keys)`, `.invoke_menu(path)`, `.scroll(direction, amount=3, ...)`, `.run_steps(steps)`, `.switch_window(...)`, `.reset_window()`, `.type_text`, `.set_value`, `.verify_state(expect)`, `.snapshot()`, `.ax().find(...)`, `.guard_evidence` |
| `windows` | `occlusion_ratio(window_id)` (1.0 = fully occluded), `main_window(pid)` (any layer), `floating_window(pid, layer=None)`, `list_app_windows(...)`, `find_window(...)`, `is_screen_locked()`, `ensure_session_unlocked()`, `capture_window(id, path)`, `display_scale(image, window)` (`CuaDriver` overlay windows filtered by default) |
| `vision` | `.capture(name) -> Shot` (carries `.occlusion`), `.stable_shot(name)` (two identical buffers), `.save_template(name, shot, box_px)`, `.locate_template(name, shot=, threshold=0.85) -> Match`, `.assert_visual(name, shot=, mask_rects=, max_diff_ratio=0.0) -> DiffResult` |

Notes that prevent dead ends:

- `press` resolves identifier → AX element → driver `element_token` by role +
  frame (2 pt). A role mismatch retries without the role filter and only
  accepts a unique match, so `press(label="alpha.md")` works for row views;
  ambiguous labels raise with the candidate roles instead of guessing. Driver snapshots omit static text from the structured
  `elements` array, so read values with `driver.value()` / `driver.text()`;
  `snapshot()["tree_markdown"]` does include text and values.
- System apps have identifiers but not the ones you expect (Calculator's buttons
  are `Six`, `Multiply`, `Equals`); prefer `driver.press(label="6")` there.
- `pixel_click` takes window-local screenshot pixels, forces background
  delivery, rejects points outside the window, and is only for Canvas/custom
  surfaces with coordinates from `locate_template` or an AX frame.
- Driver sessions are unique per run and a dead session is restarted
  automatically; `E2E_SESSION` only overrides the label.
- `AXApp.window_element()` matches an explicit `window_id` via `AXWindowNumber`,
  then CoreGraphics frame geometry (within 4 pt) and `AXTitle` fallback; if no
  candidate matches, it raises `ElementNotFound` instead of silently picking
  another window. Use `driver.switch_window(...)` / `driver.reset_window()` to
  move between Settings/auxiliary windows and the main window cleanly.
- `driver.text()` now covers `AXHeading` and falls back from empty `AXValue` to
  `AXTitle` / `AXDescription` (`include_labels=True`), and `driver.labels()`
  collects non-empty labels/descriptions directly.
- `invoke_menu(path)` uses the CUA `0.56.4` schema key `path` (`["View", "Zoom In"]`)
  with explicit `pid`, `window_id`, and `delivery_mode="background"` (legacy
  `menu_path` is rejected). Background `hotkey` / `invoke_menu` resolve
  menu-backed actions through `accessibility`; non-menu `press_key` and `scroll`
  use `synthetic_events`. A non-key background window may ignore keys such as
  `Escape` if no responder holds focus—verify state via AX and use an explicit
  button/close action when needed.
- `launch()` waits for the window to expose an AX tree, not just a
  WindowServer surface; a freshly rebuilt app otherwise looks ready while its
  SwiftUI tree is still empty and tests fail on `ElementNotFound`.
- `AppLifecycle.launch()` binds the pid that appeared because of this launch
  (never a pre-existing instance) and waits for the window bounds to settle.
  Use `app.attach(pid=..., app=..., window_id=...)` to bind a running instance
  by PID, bundle ID, or localized app name.

## Green means two things

`./Tests/E2E/run_e2e.sh` exits 0, **and**
`Tests/E2E/artifacts/<run>/manifest.json` (also `latest`) shows the launch
context, guard mode, `guarded_calls`/`observation_only`, Retina scale,
`occlusion_ratio` per capture (1.0 = fully covered and
still captured from the window buffer), per-call guard evidence, and per-step
`actual.png`/`baseline.png`/`diff.png` with `diff_ratio`, `ssim`, `bbox_px`.
Read the manifest and the images once: truncated SwiftUI text, contrast
failures, blank Metal/Charts surfaces and misplaced controls still pass pixels.

The pytest report header reflects `E2E_APP_PATH` directly when set, and
`manifest.json` records both `launch` identity and `executable_sha256` (falling
back from `CFBundleExecutable` in `Info.plist` to `Contents/MacOS/<app_stem>`
or the sole executable binary when `CFBundleExecutable` is omitted). When a
custom project fixture copies or re-signs an app outside `E2E_APP_PATH`, still
record both the source bundle path and source executable SHA-256 before cleanup.

Baselines: inspect a freshly created one before trusting it. Refreeze with
`E2E_UPDATE_BASELINES=1 ./Tests/E2E/run_e2e.sh`. Start `max_diff_ratio` at 0.0
and raise it only with evidence; mask genuinely dynamic regions in screenshot
pixels. A window size change beyond 8 px fails loudly and needs a refreeze.
Assert state first, pixels second. `E2E_EXTRA_ARGS` appends launch arguments.

## Anti-false-pass gates

- **Declare every `--e2e-*` bypass as a coverage hole**: Bypassing audio,
  global hotkeys, real screen capture, or auth/network keeps E2E deterministic,
  but leaves those paths untested. Name every bypassed subsystem in the report
  and cover it with targeted tests or real-path verification.
- **Test restart persistence and failure modes**: Verify user state persists
  across a fresh relaunch in `--e2e-root`, and test degraded/error paths (e.g.
  sign-out when an auxiliary backend is unreachable), not only in-memory happy
  paths.
- **Test post-action main-thread responsiveness**: After a heavy or async flow
  completes (OCR, save, sync), immediately fire a follow-up action or AX
  readback to catch post-completion main-thread freezes (e.g. synchronous
  CoreAudio/HAL teardown).
- **Verify the actual environment, not just the flag**: Assert a rendered pixel
  property (such as page mean/luminance) for dark/light mode; verify
  direct-capture consent with `cua-driver test --json` (`permissions status`
  showing `Screen Recording ✅` does not probe direct-capture consent).
- **Never mask red baselines**: Never bypass failing pixel baselines with
  `|| true` or widen `max_diff_ratio` to hide geometry/state drift; inspect
  `diff.png` + `actual.png` and either fix the regression or deliberately
  refreeze.

## Live-app & CUA audit metacognition

When auditing or testing live apps directly with `cua-driver` (full cost table
and `cua-call.sh`/`aggregate.py` scripts in
`~/.config/agentsync/docs/CUA_DRIVER_APP_AUDIT_GUIDE.md`):

- **Classify the window in 2 calls first** (`list_windows` + `get_window_state`):
  distinguish (1) current-Space on-screen (read + background input), (2) other
  Space (read-only, input refused `off_space_or_ax_unresolved`), (3)
  `is_on_screen:false` (`ax_window_unresolved` is macOS hiding `orderOut`
  windows, **not** automatically a product AX bug — verify `is_on_screen` before
  filing a zero-AX defect), and (4) visible zero-AX pixel-only windows (e.g.
  `WKWebView` wrappers). Re-list windows before every capture because
  PID/`window_id` drift across rebuilds.
- **Observation economics & traps**:
  - Big-window truncation is **timeout-driven** (`timeout_ms=1000` default):
    pass `timeout_ms:3000` before trusting element counts.
  - Never read menus via `get_window_state(query:"AXMenu")`: it returns the
    *frontmost* app's menu bar, not the target app's. Use `invoke_menu` with an
    explicit `path`.
  - Use `run_script` for control/label inventory sweeps (1 call vs ~30) and
    `screenshot_out_file` to keep responses ~2 KB instead of inlining base64.
  - Never assume 2x scale blindly — read reported `screenshot_width`/`height`.
  - `verify_state` is cheap (~0.8 s) when satisfied and expensive (4–6 s) when
    unsatisfied — avoid it in tight loops.
  - A `refused` input response can still carry a valid screenshot frame and
    write `screenshot_out_file`.
- **Mutation & live-content safety**: Treat every `invoke_menu`, `set_value`,
  or typing probe on live user content as irreversible. `invoke_menu` dispatches
  real mutations with `effect:"unverifiable"`, background `Edit > Undo` is often
  `background_unavailable`, and live-preview editors expose *display text* (not
  raw source) in `AXTextArea` so writing it back via `set_value` corrupts the
  document. Probe only in isolated `--e2e-root` fixtures or surfaces with a
  proven revert path.
- **5 high-ROI AX checks** (~8 calls with one `run_script` sweep): label
  coverage on buttons/toggles/fields, list-row `AXPress`/select actionability,
  readable selection state (`AXSelected`/`value`), document-tracking window
  title, and visible zero-AX windows.
- **Privacy**: AX trees are a content channel (can expose real emails, account
  names, and full document text). Keep raw audit dumps local and never paste
  them into tickets, logs, or public issues.
- **Parallel fan-out**: At most **1 agent per app** (background pixel clicks
  make a window AppKit-key for that process), **1 construct per worker** (never
  multi-test mega-dispatches), 3–4 workers practical cap on 16 GB, cap calls
  per worker (~25), check model quota first, and persist raw JSON + `metrics.tsv`
  per call so interrupted workers still leave verifiable evidence.

## Failure playbook

| Symptom | Cause / fix |
|---|---|
| `FocusViolation: cursor moved` | Only `all` mode fails this; in `auto` it means a pointer call (`pixel_click`, `scroll`, or pointer `run_steps`) moved the pointer. Use `all` for strict idle drift checks; never switch modes inside a test |
| `FocusViolation` on launch | The app activated itself: present with `orderBack(nil)`, never `NSApp.activate` |
| `ScreenLocked` | Session locked preflight (`CGSessionCopyCurrentDictionary` or `degraded_reason=screen_locked`): unlock session; teardown catches `CaptureError` so real test errors are not masked |
| `OffSpaceError` | `off_space_or_ax_unresolved`: target window is on another Space; keep test windows on the active Space |
| Stale daemon / missing socket | `ensure_daemon()` now checks socket health, cleans orphaned `cua-driver serve` processes, and retries read-only queries once |
| Snapshot timeout truncation | `snapshot()` automatically retries once with `timeout_ms=5000` when `truncation_reason` is `timeout` or `app_lookup_timeout` |
| `WindowNotFound` / empty `AXWindows` | `WindowGroup` deferred until activation. Present an AppKit window in e2e mode |
| `ElementNotFound` | Wrong identifier, no AXPress, or the app is still launching: retry with `timeout=`. An ambiguous label names the candidate roles — pass `role=` |
| `WindowMinimized` | Minimized or off-Space; leave the window on the current Space. Never unminimize or raise it |
| Black or stale capture | Locked Mac or asleep display: `caffeinate -u -t 5`, keep a display awake |
| Baseline size mismatch | Geometry changed: `app.stabilize()` after launch, then refreeze |
| Pixel test flips only sometimes | Dynamic region unmasked, animation not disabled, or no redraw hook |
| `macos-e2e doctor` failures | Grant the hosting terminal Accessibility + Screen Recording; keep a display awake |
| `px_capture_unavailable` / `direct_capture_consent_required` | `permissions status` ✅ does not probe direct-capture consent; verify with `cua-driver test --json` or ask the owner to run `cua-driver permissions grant`, or use `screencapture -l` via `macos-window-screenshot` |
| `query:"AXMenu"` shows wrong app's menus | `get_window_state` reads the *frontmost* app's menu bar; use `invoke_menu(path=[...])` instead |

## Scope

- Works (qualified on `cua-driver 0.56.4`, macOS 27.3): background launch, AX
  read (`text()` label fallback + `labels()`) + AXPress + value/`type_text`,
  background `hotkey`, `invoke_menu` (`path`), `press_key` (nav keys, F1-F12,
  single printable ASCII), `scroll`, `run_steps`, secondary-window switching,
  window-only capture, pixel baselines, template matching.
- Needs an app hook: background window presentation, accessibility identifiers,
  isolated data root, disabled animations, a non-panel way to open documents.
- Outside background allowlist / scope: `bring_to_front`, foreground delivery,
  desktop-scope targets, dangerous/system hotkeys (`cmd+q`, `cmd+tab`, `cmd+h`,
  `cmd+m`, `cmd+space`, `ctrl+space`, `cmd+option+esc`, `cmd+ctrl+q`,
  `ctrl+arrows`, `cmd+shift+g`), `drag`/`right_drag`/`right_click`/`clipboard_write`.
  Minimized/off-Space targets, locked sessions, TCC prompts, iOS, desktop
  capture, and key-window caret rasterization are also outside this workflow;
  retain exact failure evidence rather than improvising a foreground fallback.
- A run with `guarded_calls=0` is observation-only: it proves rendering, not
  background interaction. Say which one you have.

## Qualify the route before changing the environment

1. Keep driver policy and capability clear using `cua-driver describe` and
   harness qualification results (`~/.macos-e2e-toolkit/selftest/test_harness_hardening.py`).
   Always separate harness-policy refusals (`ActionRefused`) from driver/OS
   refusals (`ScreenLocked`, `OffSpaceError`, `CuaError`) and product assertions.
2. Use permitted background routes with the existing cursor/frontmost guards,
   exact `pid`/`window_id` and fresh target state. Verify selection, file bytes
   and window pixels as the contract requires. AX text insertion does not prove
   native typing; an `accessibility`-routed `invoke_menu` or menu-backed `hotkey`
   does not prove raw keyboard shortcut routing; geometry or a non-key capture
   without a caret does not prove key-window caret pixels.
3. Never bypass wrapper allowlists or guards through raw shell calls, never
   silently activate the app, and never install a hypervisor or download an OS
   image as routine CUA preparation. See the shared [capability and environment boundary](~/.config/agentsync/docs/MACOS_APP_DEVELOPMENT_GUIDE.md#cua-capability-versus-harness-policy-owner-correction-2026-11-17).

## Limits (report, do not improvise)

- A verified requirement for active/key-window input, system-wide shortcuts or
  IME candidate UI needs a separately appropriate GUI environment and scoped
  authorization. An existing suitable session may suffice; a new macOS VM is
  not the default remedy for wrapper restrictions or an untested route.
- cua-driver must start from the agent's terminal so it inherits that
  terminal's TCC grants. Capture does not use the driver: `screencapture -l`
  runs with the terminal's Screen Recording grant, so the driver's own
  ScreenCaptureKit consent is irrelevant.
- Do not weaken the guard, add a foreground fallback, or edit the harness to
  make a test pass.
- Two suites on the same bundle collide (shared windows, defaults, data root) —
  the per-bundle lock refuses the second one.
- Pixel baselines are only as deterministic as the app's restored state and
  appearance. Either isolate both in `--e2e-testing` or mask what the app
  restores; never raise `max_diff_ratio` to hide it.

Master copy is this file; `~/.agents/skills/macos-swift-e2e/SKILL.md` symlinks to it.
