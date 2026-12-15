import AppKit
import FreefallCore

/// The macOS Dock: where its bar is, and its icons as elements.
///
/// The Dock owns a window as large as the display, above every app, even
/// though only its bar is drawn and takes clicks. Anything that asks "which
/// window is on top here?" must use the bar, or the Dock seems to cover
/// everything.
enum DockBar {
    static let bundleID = "com.apple.dock"
    /// kCGDockWindowLevel: the layer of the window that holds the bar.
    static let layer = 20
    /// Icons whose name the user can tell from the screen. Minimized windows
    /// are left out: their titles (documents, pages) are not shown.
    static let listed: Set<String> = ["AXApplicationDockItem", "AXFolderDockItem", "AXTrashDockItem"]

    static var pid: pid_t? { NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).first?.processIdentifier }

    /// A Dock that hides itself is normally not on screen.
    static var autohides: Bool {
        CFPreferencesAppSynchronize(bundleID as CFString)
        return CFPreferencesGetAppBooleanValue("autohide" as CFString, bundleID as CFString, nil)
    }

    private static func list(_ pid: pid_t) -> AXNode? { AXNode.application(pid: pid).children.first { $0.role == "AXList" } }

    /// The bar in Quartz global points: from Accessibility, else the strip the
    /// Dock reserves on a display. Nil when the Dock hides itself.
    static func frame(pid: pid_t) -> CGRect? {
        guard !autohides else { return nil }
        if let f = list(pid)?.frame, f.width > 1, f.height > 1 { return f }
        let top = NSScreen.screens.first?.frame.maxY ?? 0
        return NSScreen.screens.lazy.compactMap { strip(screen: $0.frame, visible: $0.visibleFrame, top: top) }.first
    }

    /// The part of `screen` the Dock reserves (bottom, left or right), from
    /// AppKit's bottom-left coordinates to Quartz's top-left ones.
    static func strip(screen s: CGRect, visible v: CGRect, top: CGFloat) -> CGRect? {
        let r: CGRect
        if v.minY - s.minY > 1 {
            r = CGRect(x: s.minX, y: s.minY, width: s.width, height: v.minY - s.minY)
        } else if v.minX - s.minX > 1 {
            r = CGRect(x: s.minX, y: s.minY, width: v.minX - s.minX, height: s.height)
        } else if s.maxX - v.maxX > 1 {
            r = CGRect(x: v.maxX, y: s.minY, width: s.maxX - v.maxX, height: s.height)
        } else {
            return nil
        }
        return CGRect(x: r.minX, y: top - r.maxY, width: r.width, height: r.height)
    }

    /// The Dock's icons, for the element table of the whole screen.
    static func entries(mapping m: Mapping?) -> [ElementEntry<AXNode>] {
        guard let m, !autohides, let pid, let list = list(pid) else { return [] }
        return list.children.compactMap { n in
            guard n.role == "AXDockItem", listed.contains(n.subrole), !n.title.isEmpty, let f = n.frame, f.width > 1, f.height > 1,
                  let p0 = m.toShot(f.minX, f.minY),
                  let p1 = m.toShot(min(f.maxX, m.display.x + m.display.widthPt - 0.5), min(f.maxY, m.display.y + m.display.heightPt - 0.5)),
                  let snap = ElementReader.snapshot(n)
            else { return nil }
            let info = AXElementInfo(role: "AXDockItem", title: n.title, label: nil, placeholder: nil, id: nil, value: nil,
                                     x: p0.x, y: p0.y, w: max(1, p1.x - p0.x), h: max(1, p1.y - p0.y))
            return ElementEntry(info: info, actionable: true, snapshot: snap, ref: n)
        }
    }
}
