import AVFoundation
import AppKit
import FreefallCore

/// Answers `ax.query`: the actionable elements of the target app (or, only
/// in a session without a target, the frontmost app) with their frames in
/// screenshot pixels. The brain matches spoken targets ("the search field",
/// "the second result") against these before it pays for a grounding model.
public enum AXSearch {
    static let roles: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union([
        "AXStaticText", "AXCell", "AXRow", "AXImage", "AXLink", "AXDisclosureTriangle",
    ])

    /// The app AX may read. With a target set, only that target: the process
    /// instance the capture is bound to (pid plus start time) when there is
    /// one, else the target by name, bundle id or pid; nil when it is not
    /// running. Never another app then, not even the frontmost one. Only a
    /// session without a target falls back to the frontmost app.
    public static func app(target: String?, bound: ProcessIdentity? = nil) -> NSRunningApplication? {
        if let t = target {
            if let b = bound {
                guard ProcessIdentity.stillBound(b, current: ProcessIdentity.of(b.pid)) else { return nil }
                return NSRunningApplication(processIdentifier: b.pid)
            }
            return ScreenCapturer.targetProcess(t)
        }
        let own = ProcessInfo.processInfo.processIdentifier
        if let f = Apps.frontmost, f.processIdentifier != own { return f }
        return nil
    }

    /// Password fields (NSSecureTextField reports role AXTextField with
    /// subrole AXSecureTextField) are never listed, so their values never leave.
    public static func isSecure(role: String, subrole: String) -> Bool {
        role == "AXSecureTextField" || subrole == "AXSecureTextField"
    }

    public static func elements(of a: NSRunningApplication?, mapping: Mapping?, limit: Int = 300, maxNodes: Int = 4000) -> (String?, [AXElementInfo]) {
        let (name, found, _) = collect(of: a, mapping: mapping, limit: limit, maxNodes: maxNodes)
        return (name, found.map(\.1))
    }

    /// The walk behind `elements` and the element table (`ElementReader`):
    /// each listed element with its AX handle, plus the pixel rectangles of
    /// secure text fields (which are never listed) so frame tags can avoid them.
    static func collect(of a: NSRunningApplication?, mapping: Mapping?, limit: Int, maxNodes: Int, visible: ((Double, Double) -> Bool)? = nil, deadline: Date? = nil)
        -> (String?, [(AXNode, AXElementInfo)], [CGRect])
    {
        guard let a, let m = mapping else { return (nil, [], []) }
        let root = AXNode.application(pid: a.processIdentifier)
        var out: [(AXNode, AXElementInfo)] = []
        var secureRects: [CGRect] = []
        // Each node with the nearest named ancestor and the dialog text it
        // inherits (ElementContext), for the brain's safety gate.
        let windows = visible == nil ? root.allWindows : (root.activeWindow.map { [$0] } ?? [])
        var stack = windows.map { ($0, "", "") }
        var seen = 0
        while let (n, ancestor, dialog) = stack.popLast(), seen < maxNodes, out.count < limit {
            if let deadline, Date() >= deadline { break }
            seen += 1
            let role = n.role, subrole = n.subrole
            if isSecure(role: role, subrole: n.subrole) {
                if let f = n.frame, let r = pixelRect(f, mapping: m) { secureRects.append(r) }
                continue  // and nothing under it
            }
            let title = n.title, label = n.label
            if roles.contains(role), let f = n.frame, f.width > 1, f.height > 1, visible?(Double(f.midX), Double(f.midY)) ?? true,
               let p0 = m.toShot(f.minX, f.minY), let p1 = m.toShot(min(f.maxX, m.display.x + m.display.widthPt - 0.5),
                                                                     min(f.maxY, m.display.y + m.display.heightPt - 0.5))
            {
                let id = n.identifier
                let placeholder = n.string("AXPlaceholderValue") ?? ""
                let help = String((n.string(kAXHelpAttribute) ?? "").prefix(ElementContext.nameLimit))
                let value = String((n.value ?? "").prefix(120))
                let named = !(title.isEmpty && label.isEmpty && id.isEmpty && placeholder.isEmpty && value.isEmpty)
                if named || ElementContext.listsUnnamed(pressable: AXNode.pressRoles.contains(role), help: help, ancestor: ancestor) {
                    let unnamed = title.isEmpty && label.isEmpty && placeholder.isEmpty && help.isEmpty && id.isEmpty
                    out.append((n, AXElementInfo(role: role, title: title.nilIfEmpty, label: label.nilIfEmpty, placeholder: placeholder.nilIfEmpty,
                                                 id: id.nilIfEmpty, value: value.nilIfEmpty,
                                                 x: p0.x, y: p0.y, w: max(1, p1.x - p0.x), h: max(1, p1.y - p0.y),
                                                 help: help.nilIfEmpty, ancestor: unnamed ? ancestor.nilIfEmpty : nil,
                                                 dialog: dialog.nilIfEmpty)))
                }
            }
            // Text fields and buttons rarely hold more actionable children.
            if !AXNode.textRoles.contains(role) {
                let own = title.isEmpty ? label : title
                let childAncestor = ElementContext.ancestor(role: role, ownName: own, inherited: ancestor)
                let childDialog = ElementContext.isDialog(role: role, subrole: subrole, title: own) ? dialogText(n, title: own) : dialog
                stack.append(contentsOf: n.children.reversed().map { ($0, childAncestor, childDialog) })
            }
        }
        return (a.localizedName, out, secureRects)
    }

    /// An AX frame in Quartz points mapped to a clamped rectangle in frame
    /// pixels (top-left origin); nil when fully outside the captured area.
    static func pixelRect(_ f: CGRect, mapping m: Mapping) -> CGRect? {
        guard m.display.widthPt > 0, m.display.heightPt > 0 else { return nil }
        let sx = Double(m.shotW) / m.display.widthPt
        let sy = Double(m.shotH) / m.display.heightPt
        let x0 = max(0, min(Double(m.shotW), (Double(f.minX) - m.display.x) * sx))
        let y0 = max(0, min(Double(m.shotH), (Double(f.minY) - m.display.y) * sy))
        let x1 = max(0, min(Double(m.shotW), (Double(f.maxX) - m.display.x) * sx))
        let y1 = max(0, min(Double(m.shotH), (Double(f.maxY) - m.display.y) * sy))
        let r = CGRect(x: x0, y: y0, width: x1 - x0, height: y1 - y0)
        return r.width >= 1 && r.height >= 1 ? r : nil
    }

    /// A dialog's title and the text in it (static texts, a bounded walk,
    /// never under a password field), for the gate: "Delete “Report 12”?
    /// This cannot be undone."
    static func dialogText(_ d: AXNode, title: String, maxNodes: Int = 80) -> String {
        var texts: [String] = []
        var stack = d.children.reversed() as [AXNode]
        var seen = 0
        while let n = stack.popLast(), seen < maxNodes {
            seen += 1
            let role = n.role
            if isSecure(role: role, subrole: n.subrole) { continue }
            if role == "AXStaticText", let v = n.value, !v.isEmpty { texts.append(v) }
            stack.append(contentsOf: n.children.reversed())
        }
        return ElementContext.dialogText(title: title, texts: texts)
    }

    /// The focused element of the app AX may read (`app(target:bound:)`):
    /// its role, name (title, description, placeholder, help, else its
    /// nearest named ancestor) and the dialog around it. Never a value.
    /// Call it off the main thread: an app that hangs answers late.
    public static func focus(of a: NSRunningApplication?) -> (role: String, title: String, context: String)? {
        guard let a else { return nil }
        let root = AXNode.application(pid: a.processIdentifier)
        AXUIElementSetMessagingTimeout(root.element, 0.1)
        guard let f = root.focused else { return nil }
        let role = isSecure(role: f.role, subrole: f.subrole) ? "AXSecureTextField" : f.role
        var title = ElementContext.name(title: f.title, label: f.label, placeholder: f.string("AXPlaceholderValue") ?? "",
                                        help: f.string(kAXHelpAttribute) ?? "")
        var context = ""
        var p = f.parent
        var depth = 0
        while let n = p, depth < 12, n.role != "AXApplication" {
            depth += 1
            let own = n.title.isEmpty ? n.label : n.title
            if title.isEmpty, n.role != "AXWindow", !own.isEmpty { title = String(own.prefix(ElementContext.nameLimit)) }
            if context.isEmpty, ElementContext.isDialog(role: n.role, subrole: n.subrole, title: own) {
                context = dialogText(n, title: own)
            }
            if !title.isEmpty && !context.isEmpty { break }
            p = n.parent
        }
        return (role, title, context)
    }

    /// The app's on-screen window rectangles in frame pixels (the same
    /// rectangles the capture mask keeps), so the brain can check that a
    /// frame shows nothing outside them.
    public static func windowRects(of a: NSRunningApplication?, mapping: Mapping?) -> [[Int]] {
        guard let a, let m = mapping else { return [] }
        return CaptureSource.maskRects(windows: ScreenCapturer.windowBounds(pid: a.processIdentifier), mapping: m)
    }
}

extension String {
    var nilIfEmpty: String? { isEmpty ? nil : self }
}

/// Plays the live agent's voice (PCM16 24 kHz mono chunks) as it streams in.
public final class VoicePlayer {
    let engine = AVAudioEngine()
    let node = AVAudioPlayerNode()
    let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24_000, channels: 1, interleaved: false)!
    var started = false
    public var onLevel: ((Double) -> Void)?

    public init() {}

    public func play(_ pcm: Data) {
        let n = pcm.count / 2
        guard n > 0, let buf = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(n)) else { return }
        buf.frameLength = AVAudioFrameCount(n)
        var samples = [Int16](repeating: 0, count: n)
        _ = samples.withUnsafeMutableBytes { pcm.copyBytes(to: $0) }
        let dst = buf.floatChannelData![0]
        for i in 0..<n { dst[i] = Float(Int16(littleEndian: samples[i])) / 32768 }
        onLevel?(AudioLevel.level(samples))
        if !started {
            engine.attach(node)
            engine.connect(node, to: engine.mainMixerNode, format: format)
            do { try engine.start() } catch { return }
            node.play()
            started = true
        }
        node.scheduleBuffer(buf)
    }

    /// Barge-in: drop whatever is still queued.
    public func flush() {
        guard started else { return }
        node.stop()
        node.play()
    }

    public func stop() {
        guard started else { return }
        node.stop()
        engine.stop()
        started = false
    }
}
