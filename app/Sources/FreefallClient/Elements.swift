import AppKit
import FreefallCore

/// A recognized-text row: a box in frame pixels. There is no AX handle to
/// re-read; the box is clicked directly.
public struct TextTarget: Equatable, Sendable {
    public var x: Int
    public var y: Int
    public var w: Int
    public var h: Int
    public init(x: Int, y: Int, w: Int, h: Int) {
        self.x = x
        self.y = y
        self.w = w
        self.h = h
    }
}

public enum ElementTarget {
    case ax(AXNode)
    case text(TextTarget)
}

/// Reads the target app's element table (`ax.elements`) with the same walk
/// `ax.query` uses (`AXSearch`), and re-reads one element before acting.
/// When the app exposes few AX elements, on-device text recognition adds
/// `source: "text"` rows from the same frame; boxes overlapping a secure
/// field are dropped.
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
    /// Recognize frame text only when AX exposes fewer elements than this.
    public static let textThreshold = 10

    /// A full-display overlay can receive clicks only on a small part of its
    /// surface. Resolve that ambiguity with a system-wide hit test, never the
    /// target app's own hit test (which also sees through other windows).
    static func visibleAt(_ x: Double, _ y: Double, stack: [StackedWindow],
                          display: DisplayGeometry?, target: pid_t?,
                          hit: (CGPoint) -> pid_t?) -> Bool {
        guard let front = stack.first(where: { $0.contains(x, y) }) else { return false }
        if front.isTarget { return true }
        guard let d = display, let pid = target, pid > 0, d.contains(x, y),
              front.x <= d.x, front.y <= d.y,
              front.x + front.w >= d.x + d.widthPt, front.y + front.h >= d.y + d.heightPt,
              stack.contains(where: { $0.isTarget && $0.contains(x, y) }) else { return false }
        return hit(CGPoint(x: x, y: y)) == pid
    }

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
    public static func table(of app: NSRunningApplication?, mapping: Mapping?, jpeg: Data? = nil, recognizer: TextRecognizing? = nil, limit: Int = ElementOrdering.defaultLimit,
                             stack: [StackedWindow]? = nil, budget: Double? = nil,
                             dock: [ElementEntry<AXNode>] = [])
        -> (entries: [ElementEntry<ElementTarget>], truncated: Bool, textMs: Double?)
    {
        let (entries, truncated, ms, _) = readTable(of: app, mapping: mapping, jpeg: jpeg, recognizer: recognizer, limit: limit, stack: stack, budget: budget, dock: dock)
        return (entries, truncated, ms)
    }

    /// The table plus the pixel rects of secure text fields in the frame, so
    /// Set-of-Mark tags can be kept off password fields.
    public static func readTable(of app: NSRunningApplication?, mapping: Mapping?, jpeg: Data? = nil, recognizer: TextRecognizing? = nil, limit: Int = ElementOrdering.defaultLimit,
                                 stack: [StackedWindow]? = nil, budget: Double? = nil, dock: [ElementEntry<AXNode>] = [])
        -> (entries: [ElementEntry<ElementTarget>], truncated: Bool, textMs: Double?, secureRects: [CGRect])
    {
        let deadline = budget.map { Date().addingTimeInterval($0) }
        let target = app?.processIdentifier
        let visible = stack.map { s in
            { (x: Double, y: Double) in
                visibleAt(x, y, stack: s, display: mapping?.display, target: target) {
                    AXNode.systemWide.element(at: $0)?.pid
                }
            }
        }
        let (_, found, secureRects) = AXSearch.collect(of: app, mapping: mapping, limit: limit * 3, maxNodes: 4000, visible: visible, deadline: deadline)
        let late = deadline.map { Date() >= $0 } ?? false
        var entries: [ElementEntry<ElementTarget>] = found.compactMap { node, info in
            guard let snap = snapshot(node) else { return nil }
            return ElementEntry(info: info, actionable: actionable.contains(info.role), snapshot: snap, ref: .ax(node))
        }
        var textMs: Double?
        if !late, entries.count < textThreshold, let m = mapping, let jpeg, let recognizer, let pid = app?.processIdentifier {
            let t0 = Date()
            let foundText = recognizer.recognize(jpeg: jpeg, width: m.shotW, height: m.shotH)
            textMs = Date().timeIntervalSince(t0) * 1000
            let secure = secureRects.map { m.globalRect(x: Int($0.minX), y: Int($0.minY), w: Int(ceil($0.width)), h: Int(ceil($0.height))) }
            entries += textEntries(foundText, mapping: m, pid: pid, secureRects: secure).filter { row in
                guard let c = row.snapshot.center else { return false }
                return visible?(c.x, c.y) ?? true
            }
        }
        let icons = dock.map { ElementEntry(info: $0.info, actionable: $0.actionable, snapshot: $0.snapshot, ref: ElementTarget.ax($0.ref)) }
        let (numbered, cut) = ElementOrdering.numbered(entries, limit: limit, last: icons)
        return (numbered, cut || late || found.count >= limit * 3, textMs, secureRects)
    }

    /// Turn recognized lines into table rows: clamp boxes to the frame, map
    /// them to global points, and drop any box intersecting a secure field.
    public static func textEntries(_ found: [RecognizedText], mapping m: Mapping, pid: pid_t, secureRects: [CGRect],
                                   limit: Int = TextRecognition.maxRows) -> [ElementEntry<ElementTarget>] {
        var out: [ElementEntry<ElementTarget>] = []
        for row in TextRecognition.rows(found, width: m.shotW, height: m.shotH, limit: limit) {
            let x0 = max(0, Int(row.rect.minX.rounded(.down)))
            let y0 = max(0, Int(row.rect.minY.rounded(.down)))
            let x1 = min(m.shotW, Int(row.rect.maxX.rounded(.up)))
            let y1 = min(m.shotH, Int(row.rect.maxY.rounded(.up)))
            guard x1 > x0, y1 > y0 else { continue }
            let w = x1 - x0, h = y1 - y0
            let global = m.globalRect(x: x0, y: y0, w: w, h: h)
            guard !secureRects.contains(where: { $0.intersects(global) }) else { continue }
            let name = String(row.text.prefix(ElementContext.nameLimit))
            let info = AXElementInfo(role: "text", label: name, x: x0, y: y0, w: w, h: h, source: "text")
            let snap = ElementSnapshot(role: "text", name: name,
                                       frame: [Double(global.minX), Double(global.minY), Double(global.width), Double(global.height)],
                                       enabled: true, pid: pid)
            out.append(ElementEntry(info: info, actionable: true, snapshot: snap,
                                    ref: .text(TextTarget(x: x0, y: y0, w: w, h: h))))
        }
        return out
    }
}
