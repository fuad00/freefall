import AppKit
import Testing
@testable import FreefallApp

@MainActor @Test func floatingMicUsesTheVisibleTopRightAndRestoresRelativePlacement() {
    let external = NSRect(x: -1920, y: 80, width: 1920, height: 1040)
    let laptop = NSRect(x: 0, y: 25, width: 1440, height: 830)
    for display in [external, laptop] {
        let topRight = FloatingMicPanel.origin(in: display, saved: nil)
        #expect(topRight.x == display.maxX - FloatingMicPanel.size.width - 16)
        #expect(topRight.y == display.maxY - FloatingMicPanel.size.height - 16)
    }
    let moved = NSPoint(x: -1150, y: 600)
    let saved = FloatingMicPanel.relative(moved, in: external)
    #expect(FloatingMicPanel.origin(in: external, saved: saved) == moved)
    let restored = NSRect(origin: FloatingMicPanel.origin(in: laptop, saved: saved), size: FloatingMicPanel.size)
    #expect(laptop.contains(restored))
}

@MainActor @Test func draggingFromTheMicButtonDoesNotToggleIt() throws {
    let state = onboardingState()
    let panel = FloatingMicPanel(state: state, openCommands: {}, hide: {})
    state.showDisclosure = {}
    state.consent = .init()
    panel.setFrameOrigin(NSPoint(x: 80, y: 80))
    func mouse(_ type: NSEvent.EventType, _ location: NSPoint) throws {
        let event = try #require(NSEvent.mouseEvent(with: type, location: location, modifierFlags: [],
            timestamp: 0, windowNumber: panel.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: 1))
        panel.sendEvent(event)
    }
    let mic = NSPoint(x: 20, y: 20)
    try mouse(.leftMouseDown, mic)
    try mouse(.leftMouseDragged, NSPoint(x: 58, y: 40))
    #expect(panel.frame.origin == NSPoint(x: 118, y: 100))
    try mouse(.leftMouseUp, mic)
    #expect(!state.needsDisclosure)
    try mouse(.leftMouseDown, mic)
    try mouse(.leftMouseUp, mic)
    #expect(state.needsDisclosure)
}
