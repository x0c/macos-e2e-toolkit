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

## 2. Present a background window without activation

In your `NSApplicationDelegate.applicationDidFinishLaunching`:

```swift
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var e2eWindow: NSWindow?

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
        self.e2eWindow = window
    }
}
```

## 3. Keep state isolated and AX semantics clean

- **Data isolation**: Check `E2ERuntime.dataRootURL` *before* initializing your database, settings store, or restored workspace state, so E2E never reads or mutates user documents.
- **Redraw after state changes**: When an occluded background window mutates state, trigger `window.displayIfNeeded()` and `CATransaction.flush()` so `screencapture -l` captures fresh pixels.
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
