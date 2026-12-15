import AppKit
import FreefallCore

/// Reads the target app's element table (`ax.elements`) with the same walk
/// `ax.query` uses (`AXSearch`), and re-reads one element before acting.
///
/// Privacy: in Private mode only the app the capture is bound to (pid plus
/// start time) is read. On the whole screen without a target app it is the app
/// in front, and only elements the user can see: one covered by another app's
/// window is never listed, because the screenshot does not show it either.
/// The Dock's icons come after them (`DockBar`).
/// Password fields and what is under them are never listed; elements whose
/// top-left is not on the frame are skipped.
public enum ElementReader {
    /// Roles the model acts on directly (listed first).
    static let actionable: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union(["AXCell", "AXRow"])

    public static func snapshot(_ n: AXNode) -> ElementSnapshot? {
        let role = n.role
        guard !role.isEmpty, let f = n.frame else { return nil }  // gone, or not on screen
        let name = [n.title, n.label, n.string("AXPlaceholderValue") ?? "", n.identifier].joined(separator: "\u{1F}")
        return ElementSnapshot(role: role, name: name, frame: [Double(f.minX), Double(f.minY), Double(f.width), Double(f.height)],
                               enabled: n.enabled, pid: n.pid)
    }

    /// The numbered table for one frame: actionable and enabled first, at most `limit`.
    /// `stack` (every on-screen window, front to back, the app's marked as
    /// target) drops what another window covers; `budget` caps the walk in
    /// seconds and marks a table it cut short as truncated. `dock` goes last
    /// and always fits: the app's elements get the rest of `limit`.
    public static func table(of app: NSRunningApplication?, mapping: Mapping?, limit: Int = ElementOrdering.defaultLimit,
                             stack: [StackedWindow]? = nil, budget: Double? = nil,
                             dock: [ElementEntry<AXNode>] = [])
        -> (entries: [ElementEntry<AXNode>], truncated: Bool)
    {
        let (entries, truncated, _) = readTable(of: app, mapping: mapping, limit: limit, stack: stack, budget: budget, dock: dock)
        return (entries, truncated)
    }

    /// The table plus the pixel rects of secure text fields in the frame, so
    /// Set-of-Mark tags can be kept off password fields.
    public static func readTable(of app: NSRunningApplication?, mapping: Mapping?, limit: Int = ElementOrdering.defaultLimit,
                                 stack: [StackedWindow]? = nil, budget: Double? = nil, dock: [ElementEntry<AXNode>] = [])
        -> (entries: [ElementEntry<AXNode>], truncated: Bool, secureRects: [CGRect])
    {
        let deadline = budget.map { Date().addingTimeInterval($0) }
        let visible = stack.map { s in { (x: Double, y: Double) in CaptureSource.showsTarget(x, y, stack: s) } }
        let (_, found, secureRects) = AXSearch.collect(of: app, mapping: mapping, limit: limit * 3, maxNodes: 4000, visible: visible, deadline: deadline)
        let late = deadline.map { Date() >= $0 } ?? false
        let entries: [ElementEntry<AXNode>] = found.compactMap { node, info in
            guard let snap = snapshot(node) else { return nil }
            return ElementEntry(info: info, actionable: actionable.contains(info.role), snapshot: snap, ref: node)
        }
        let (numbered, cut) = ElementOrdering.numbered(entries, limit: limit, last: dock)
        return (numbered, cut || late || found.count >= limit * 3, secureRects)
    }
}
