import AppKit
import Combine
import SwiftUI

/// An accessory window that leaves typing and focus with the app underneath.
final class FloatingMicPanel: NSPanel {
    private let defaults: UserDefaults
    private let toggleMic: () -> Void
    private var displayTimer: Timer?
    private var activeDisplay: CGDirectDisplayID?
    private var visibleArea = NSRect.zero
    private var pressedAt: NSPoint?
    private var pressedOrigin = NSPoint.zero
    private var dragged = false
    static let size = NSSize(width: 118, height: 42)

    init(state: AppState, openCommands: @escaping () -> Void, hide: @escaping () -> Void) {
        defaults = state.defaults
        toggleMic = { state.toggleFloatingMic() }
        super.init(contentRect: NSRect(origin: .zero, size: Self.size),
                   styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        title = "Freefall microphone"
        setAccessibilityLabel(title)
        level = .floating
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        sharingType = .none
        contentView = MicHost(rootView: FloatingMicView(state: state, openCommands: openCommands, hide: hide))
    }

    static func origin(in area: NSRect, saved: [Double]?) -> NSPoint {
        let dx = max(0, area.width - size.width), dy = max(0, area.height - size.height)
        guard let saved, saved.count == 2, saved.allSatisfy({ $0.isFinite && (0...1).contains($0) }) else {
            return NSPoint(x: area.minX + max(0, dx - 16), y: area.minY + max(0, dy - 16))
        }
        return NSPoint(x: area.minX + dx * saved[0], y: area.minY + dy * saved[1])
    }

    static func relative(_ point: NSPoint, in area: NSRect) -> [Double] {
        [min(1, max(0, (point.x - area.minX) / max(1, area.width - size.width))),
         min(1, max(0, (point.y - area.minY) / max(1, area.height - size.height)))]
    }

    private func placeOnDisplay(at point: NSPoint, saveDrag: Bool = false) {
        guard let display = NSScreen.screens.first(where: { $0.frame.contains(point) }) ?? screen ?? NSScreen.main,
              let id = display.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber else { return }
        let area = display.visibleFrame
        guard saveDrag || id.uint32Value != activeDisplay || area != visibleArea else { return }
        guard let uuid = CGDisplayCreateUUIDFromDisplayID(id.uint32Value)?.takeRetainedValue() else { return }
        let key = "floatingMicPosition." + (CFUUIDCreateString(nil, uuid) as String)
        if saveDrag { defaults.set(Self.relative(frame.origin, in: area), forKey: key) }
        activeDisplay = id.uint32Value
        visibleArea = area
        setFrameOrigin(Self.origin(in: area, saved: defaults.array(forKey: key) as? [Double]))
    }

    func showOnCurrentDisplay() {
        activeDisplay = nil
        placeOnDisplay(at: NSEvent.mouseLocation)
        orderFrontRegardless()
        displayTimer?.invalidate()
        let timer = Timer.scheduledTimer(withTimeInterval: 0.7, repeats: true) { [weak self] _ in
            guard let self, self.isVisible, self.pressedAt == nil else { return }
            self.placeOnDisplay(at: NSEvent.mouseLocation)
        }
        timer.tolerance = 0.2
        displayTimer = timer
    }

    override func orderOut(_ sender: Any?) {
        displayTimer?.invalidate()
        displayTimer = nil
        pressedAt = nil
        super.orderOut(sender)
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .leftMouseDown where !event.modifierFlags.contains(.control):
            pressedAt = convertPoint(toScreen: event.locationInWindow)
            pressedOrigin = frame.origin
            dragged = false
        case .leftMouseDragged, .leftMouseUp:
            guard let start = pressedAt else { super.sendEvent(event); return }
            let point = convertPoint(toScreen: event.locationInWindow)
            let dx = point.x - start.x, dy = point.y - start.y
            dragged = dragged || hypot(dx, dy) >= 4
            if dragged { setFrameOrigin(NSPoint(x: pressedOrigin.x + dx, y: pressedOrigin.y + dy)) }
            if event.type == .leftMouseUp {
                pressedAt = nil
                if dragged { placeOnDisplay(at: point, saveDrag: true) }
                else if frame.contains(point) { toggleMic() }
            }
        default:
            super.sendEvent(event)
        }
    }

    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

private final class MicHost: NSHostingView<FloatingMicView> {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

struct FloatingMicView: View {
    @ObservedObject var state: AppState
    let openCommands: () -> Void
    let hide: () -> Void
    @ViewState private var level = 0.0

    var body: some View {
        HStack(spacing: 0) {
            Button {
                state.toggleFloatingMic()
            } label: {
                HStack(spacing: 6) {
                    ZStack {
                        Circle().fill(state.listening || state.live ? P.canopy : P.surfaceSunken)
                        Image(systemName: state.listening || state.live ? "mic.fill" : "mic.slash.fill")
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundStyle(state.listening || state.live ? Color.white : P.ink2)
                    }.frame(width: 27, height: 27)
                    Text(state.floatingMicLabel).font(T.label).foregroundStyle(P.ink)
                        .lineLimit(1).minimumScaleFactor(0.8)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(state.floatingMicAction)
            .accessibilityValue(state.floatingMicLabel)
            .help(state.floatingMicHelp)
            Image(systemName: "circle.grid.2x3.fill")
                .foregroundStyle(.secondary)
                .frame(width: 19).padding(.trailing, 4)
                .accessibilityHidden(true)
        }
        .padding(3)
        .background(.regularMaterial, in: Capsule())
        .overlay {
            Capsule().strokeBorder(state.listening ? P.canopy.opacity(0.35 + level * 0.65) : P.hairlineStrong,
                                   lineWidth: state.listening ? 1 + level * 2 : 0.7)
                .allowsHitTesting(false)
        }
        .frame(width: FloatingMicPanel.size.width, height: FloatingMicPanel.size.height)
        .contextMenu {
            Button("Open command window", action: openCommands)
            Button("Hide floating mic", action: hide)
        }
        .onReceive(state.inputLevel.throttle(for: .milliseconds(90), scheduler: RunLoop.main, latest: true)) {
            if level != $0 { level = $0 }
        }
    }
}
