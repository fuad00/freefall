import Testing
@testable import FreefallCore

/// #1051: after `open "App"`, can the frames show App's window?
@Suite struct WindowViewTests {
    let main = (x: 0.0, y: 0.0, w: 1280.0, h: 800.0)
    let app = StackedWindow(x: 100, y: 100, w: 800, h: 600, isTarget: true)

    func other(_ x: Double, _ y: Double, _ w: Double, _ h: Double) -> StackedWindow {
        StackedWindow(x: x, y: y, w: w, h: h, isTarget: false)
    }

    @Test func aWindowInFrontIsShown() {
        #expect(WindowView.of(stack: [app, other(0, 0, 1280, 800)], area: main) == .shown)
    }

    @Test func aWindowBehindAnotherIsCovered() {
        #expect(WindowView.of(stack: [other(0, 0, 1280, 800), app], area: main) == .covered)
        // Most of it behind a window, a strip still in front: still covered.
        #expect(WindowView.of(stack: [other(0, 0, 1280, 650), app], area: main) == .covered)
        // Half of it in front is enough to see it.
        #expect(WindowView.of(stack: [other(0, 0, 500, 800), app], area: main) == .shown)
    }

    @Test func aWindowOnAnotherDisplayIsNotShown() {
        let second = StackedWindow(x: 1400, y: 0, w: 800, h: 600, isTarget: true)
        #expect(WindowView.of(stack: [second], area: main) == .otherDisplay)
        // One window here and one on the other display: judged by the one here.
        #expect(WindowView.of(stack: [second, app], area: main) == .shown)
    }

    @Test func windowsThatAreAllOffScreenAreNotShown() {
        // iTerm2 full screen: Chrome's windows are on another Space.
        let elsewhere = StackedWindow(x: 0, y: 39, w: 1800, h: 1130, isTarget: true)
        #expect(WindowView.of(stack: [other(0, 0, 1280, 800)], offScreen: [elsewhere], area: main) == .offScreen)
        // A window on screen decides, whatever else is off screen.
        #expect(WindowView.of(stack: [app], offScreen: [elsewhere], area: main) == .shown)
        // Only tab strips and toolbars off screen: still nothing to tell.
        let strip = StackedWindow(x: 0, y: 39, w: 1800, h: 41, isTarget: true)
        #expect(WindowView.of(stack: [], offScreen: [strip], area: main) == nil)
    }

    @Test func noUsefulWindowSaysNothing() {
        #expect(WindowView.of(stack: [other(0, 0, 1280, 800)], area: main) == nil)  // still launching
        let statusItem = StackedWindow(x: 900, y: 0, w: 24, h: 22, isTarget: true)
        #expect(WindowView.of(stack: [statusItem], area: main) == nil)
    }
}
