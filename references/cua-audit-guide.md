# Background GUI App Audit with `cua-driver`

How to audit a local macOS app's real UI through `cua-driver` in the background — without moving the cursor, changing the frontmost app, or switching Spaces — and how to fan that out safely across multiple agents.

## Control plane

- **One agent per app (and window).** Background pixel clicks make the target window AppKit-key for that process, and `press_key`/`hotkey` land on the key window, so two workers inside the same app will race each other.
- **Background only.** Never use `delivery_mode:"foreground"`, `bring_to_front`, `open` without `-g`, `osascript … activate`, System Events mutation, `cliclick`, `target:{kind:"desktop"}`, or `set_window_frame`. Record the frontmost app (read-only) and `list_windows.current_space_id` before and after; report deviations rather than repairing them.
- **Instrument every call to disk** so an interrupted or quota-limited worker still leaves verifiable data:

```bash
CUA_AUDIT_LOG="$OUT/metrics.tsv" CUA_AUDIT_SESSION="audit-<slug>" \
  macos-e2e audit-call get_window_state '{"session":"audit-<slug>","pid":1234,"window_id":567,"query":"AXTextArea","include_screenshot":false}'
```

Aggregate a multi-app run with:

```bash
macos-e2e audit-aggregate <audit-root>
```

Use the same slug in the JSON `session` field; a fresh read invalidates older tokens for that window in that session only.

## Observation economics

Typical wall times and payloads on an idle host (one worker):

| Read shape | Latency | Payload | Best used for |
|---|---|---|---|
| `query:"AXTextArea"` (targeted) | ~320–350 ms | ~1.2 KB | Normal first look |
| Full markdown, ~250-element window | ~300 ms | ~5 KB | Structure scan of a small window |
| `since:"latest"` after any action | ~320 ms | diff only | Post-action check (also reports `focused_element`) |
| `max_depth:3` on a dense editor | 160–3,000 ms | ~25 KB | Too heavy as a default |
| `tree_format:"elements"` full table | varies | ~100 KB | Only when `selected`/`frame`/`parent_index` are required |
| `verify_state` (satisfied) | ~800 ms | small | Stable postcondition |
| `verify_state` (`unknown`/`unsatisfied`) | 4,100–6,000 ms | small | Avoid in loops (polls ~25 times at ~200 ms) |
| `list_apps` | varies | ~33 KB | Call once, not per window |

Key rules:

- **Truncation on large windows is timeout-driven**, not the 250-node cap: `timeout_ms` defaults to `1000` and returns `truncated:true`, `truncation_reason:"timeout"`, `elements_complete:false`. Pass `timeout_ms:3000` with `max_depth:3` and repeat a read before trusting an element count.
- **Do not read menus with `get_window_state`.** `query:"AXMenu"` returns the *frontmost* app's menu bar, not the target app's. Use `invoke_menu` with an explicit `path` instead.
- **Keep one read shape per window.** `since:"latest"` requires that exact shape and falls back to `since_status:"too_much_changed"` after a Space switch.
- **Use `run_script` for inventory sweeps:** counting buttons, tabs, and static texts in one `run_script` over `app.query({role})` takes 1 call (~3 s, ~1.4 KB) versus ~30 sequential calls.
- **Batch with `run_steps`:** put `pid` and `window_id` at the top level and pass only `element_token` inside each step. Batches validate before executing (`executed:0` on schema errors).
- **Direct-capture PNGs:** pass `screenshot_out_file` with an absolute path so the PNG writes to disk while the JSON response stays ~1–2 KB instead of inlining base64. Never assume 2x scale blindly — read the reported `screenshot_width`/`screenshot_height`.

## Window-state taxonomy

Classify every target in 2 calls (`list_windows` + `get_window_state`) before planning actions:

| State | Signature | Observation | Background input |
|---|---|---|---|
| Current Space, on screen | `windows_count >= 1`, elements returned | Works | Works |
| Other Space, on screen | `current_space_id` differs from desktop's | Works | Refused (`off_space_or_ax_unresolved`) |
| `is_on_screen:false` (hidden / `orderOut`) | `degraded:true`, `degraded_reason: ax_window_unresolved` | Empty AX tree; PNG works with capture consent | Refused (`off_space_or_ax_unresolved`) |
| Visible window exposing 0 `AXWindow` | `ax_enumeration.windows_count:0`, `element_count:0` | Empty AX tree; PNG works with capture consent | Pixel-only after capture consent |

Always check `is_on_screen` before filing a zero-AX defect: macOS intentionally omits `AXWindow` mappings for `orderOut`/hidden windows. Re-list windows before every capture because PIDs and `window_id`s drift across app rebuilds.

## Capture consent boundary

- `cua-driver permissions status` showing `Screen Recording ✅` does **not** prove direct-capture consent (it intentionally skips the prompt-triggering probe).
- Before relying on `cua-driver` screenshots or pixel routes, verify with `cua-driver test --json` (`screen_read: pass`). If refused with `px_capture_unavailable` / `direct_capture_consent_required`, ask the user to run `cua-driver permissions grant` once, or use `screencapture -l <window_id>` (via `macos-e2e capture`).
- A response with input `refused` can still carry a valid frame and write `screenshot_out_file`.

## Live-content mutation safety

- Treat every `invoke_menu`, `set_value`, or typing probe on live user content as irreversible.
- `invoke_menu` dispatches real app mutations even when it reports `effect:"unverifiable"`. Background `Edit > Undo` frequently refuses with `background_unavailable`, and synthetic `cmd+z` may be ignored by non-key windows.
- On live-preview Markdown/rich-text editors, `AXTextArea`'s `AXValue` is often the **rendered display string**, not the raw source. Writing it back via `set_value` corrupts the document.
- Probe mutations only in isolated `--e2e-root` fixtures or disposable scratch surfaces with a proven revert path.

## 5 high-ROI accessibility checks

Run these with one `run_script` sweep (~8 calls total):

1. **Label coverage:** `app.query({role:"button"})` (and `checkbox`, `textfield`) — flag controls with empty labels/descriptions.
2. **Row actionability:** verify list rows expose `AXPress` or `AXSelected` directly rather than hiding the label on a child `AXStaticText` with no row action.
3. **Selection truth:** verify the active item is readable via `AXSelected` or `AXValue`, not only painted as a visual highlight.
4. **Window title context:** verify document windows sync `window.title` to the active document instead of a constant app name.
5. **Visible zero-AX windows:** flag any on-screen window with `element_count:0` (except intentional WebView/Canvas surfaces).

## Privacy and parallel fan-out

- **Privacy:** AX trees expose real document text, emails, and account names. Keep raw audit dumps local and never paste them into public issues or tickets.
- **Capability vs. harness policy:** Separate harness-policy refusals (`ActionRefused` from `SafeDriver` allowlists) from OS/driver refusals (`ScreenLocked`, `OffSpaceError`, `CuaError`). Never weaken guards, silently activate apps, or spin up a macOS VM as a routine workaround for a wrapper restriction.
- **Multi-agent fan-out:** Assign disjoint apps (at most 1 agent per app), slice GUI work by **one construct per worker**, keep concurrency to 3–4 workers on 16 GB hosts, cap calls (~25/worker), and always verify worker claims by reading raw JSON/`metrics.tsv` and re-running key assertions yourself.
