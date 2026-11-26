# Minimal Swift App Integration for Background macOS E2E

A macOS SwiftUI app launched in the background (`open -g -n -a`) will normally defer creating a layer-0 `WindowGroup` window until activated, which causes `WindowNotFound` in focus-safe E2E runs.

Drop a small runtime helper like the one below into your app target so `--e2e-testing` runs deterministically in the background without touching real user data or stealing focus.

## 1. Parse E2E flags (`E2ERuntime.swift`)

```swift
import AppKit
import SwiftUI

enum E2ERuntime {
    static let isEnabled: Bool = CommandLine.arguments.contains("--e2e-testing")

    static var dataRootURL: URL? {
        guard let value = argumentValue(for: "--e2e-root") ?? argumentValue(for: "--e2e-data-root") else {
            return nil
        }
        return URL(fileURLWithPath: value, isDirectory: true)
    }

    static var windowSize: CGSize? {
        guard let raw = argumentValue(for: "--e2e-window-size") else { return nil }
        let parts = raw.lowercased().split(separator: "x")
        guard parts.count == 2, let w = Double(parts[0]), let h = Double(parts[1]) else { return nil }
        return CGSize(width: w, height: h)
    }

    static var forcedAppearance: NSAppearance? {
        guard isEnabled else { return nil }
        let mode = argumentValue(for: "--e2e-appearance")?.lowercased() ?? "light"
        return NSAppearance(named: mode == "dark" ? .darkAqua : .aqua)
    }

    private static func argumentValue(for flag: String) -> String? {
        guard let idx = CommandLine.arguments.firstIndex(of: flag),
              idx + 1 < CommandLine.arguments.count else { return nil }
        return CommandLine.arguments[idx + 1]
    }
}
```

## 2. Present a single background window without activation

On newer macOS versions, a SwiftUI `WindowGroup` may still spawn an extra default window alongside your AppKit E2E window, causing `main_window()` to pick the larger `WindowGroup` window instead. Avoid dual windows by suppressing the SwiftUI scene content under `E2ERuntime.isEnabled` (a 1×1 hidden placeholder below the harness's 80×60 window filter, or closing any non-E2E windows in `applicationDidFinishLaunching`):

```swift
@main
struct MyApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate

    var body: some Scene {
        WindowGroup {
            if E2ERuntime.isEnabled {
                Color.clear.frame(width: 1, height: 1)
            } else {
                RootContentView()
            }
        }
    }
}
```

In your `NSApplicationDelegate.applicationDidFinishLaunching`:

```swift
final class AppDelegate: NSObject, NSApplicationDelegate {
    private static weak var e2eWindow: NSWindow?

    static func flushE2ERedraw() {
        DispatchQueue.main.async {
            guard let window = e2eWindow else { return }
            window.contentView?.needsDisplay = true
            window.displayIfNeeded()
            CATransaction.flush()
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard E2ERuntime.isEnabled else { return }

        // 1. Lock appearance (deterministic light by default, selectable via --e2e-appearance dark)
        NSApp.appearance = E2ERuntime.forcedAppearance

        // 2. Host your root view in an AppKit NSWindow
        let size = E2ERuntime.windowSize ?? CGSize(width: 720, height: 480)
        let style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView]
        let window = NSWindow(
            contentRect: NSRect(origin: .zero, size: size),
            styleMask: style,
            backing: .buffered,
            defer: false
        )
        window.title = "MyApp"
        window.contentView = NSHostingView(rootView: RootContentView().transaction { $0.animation = nil })
        window.center()

        // 3. Present behind all other windows on the current Space (never NSApp.activate / makeKeyAndOrderFront)
        window.orderBack(nil)
        window.displayIfNeeded()
        CATransaction.flush()
        Self.e2eWindow = window
    }
}
```

Trigger `AppDelegate.flushE2ERedraw()` inside SwiftUI `.onChange(of: ...)` whenever state changes so occluded background captures never read stale pixels.

## 3. Keep state isolated and AX semantics clean

- **Data isolation**: Check `E2ERuntime.dataRootURL` *before* initializing your database, settings store, or restored workspace state, so E2E never reads or mutates user documents. Pass `--e2e-root <tmp_dir>` from your `Tests/E2E/conftest.py` fixture or `e2e.json`.
- **Real AX semantics**:
  - Add `.accessibilityIdentifier("module.component.action")` on interactive controls and asserted outputs.
  - Combine custom list rows into one actionable AX element:

```swift
HStack {
    Text(item.title)
    Spacer()
    Text(item.subtitle).foregroundStyle(.secondary)
}
.contentShape(Rectangle())
.onTapGesture { open(item) }
.accessibilityElement(children: .combine)
.accessibilityLabel(item.title)
.accessibilityValue(item.subtitle)
.accessibilityAddTraits(.isButton)
.accessibilityIdentifier("sidebar.row.\(item.id)")
```

- **Sync window title to active document**: Update `window.title` whenever the selected document/tab changes (even when `titleVisibility = .hidden`) so window-scoped automation and assistive tech know which document is open.

## 4. Packaging a SwiftPM executable as an `.app`

`macos-e2e` launches bundles via `open -g -n -a` and reads `Contents/Info.plist`. For pure SwiftPM (`Package.swift`) projects that emit a bare binary instead of an Xcode `.app`, add a tiny packaging script and invoke it before `macos-e2e run`:

```bash
#!/bin/bash
set -euo pipefail
APP_NAME="MyApp"
BUNDLE_ID="com.example.MyApp"
swift build
BIN="$(swift build --show-bin-path)/$APP_NAME"
APP_DIR="./$APP_NAME.app"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS"
cp "$BIN" "$APP_DIR/Contents/MacOS/$APP_NAME"
cat > "$APP_DIR/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleExecutable</key><string>$APP_NAME</string>
  <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
  <key>CFBundlePackageType</key><string>APPL</string>
</dict></plist>
PLIST
codesign --force --sign - "$APP_DIR"
```
