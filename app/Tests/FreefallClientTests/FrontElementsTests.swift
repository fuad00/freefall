import AppKit
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Element tables on the whole screen, where no target app is named.
@Suite struct FrontElementsTests {
    @Test func listsElementsOnTheWholeScreenButNotInPrivateModeWithoutAnApp() {
        #expect(ClientSession.listsElements(capture: .screen, targetApp: nil))
        #expect(ClientSession.listsElements(capture: .app, targetApp: "FixtureApp"))
        #expect(!ClientSession.listsElements(capture: .app, targetApp: nil))
    }

    @Test func coveredPointsDoNotShowTheTarget() {
        let stack = [StackedWindow(x: 0, y: 0, w: 50, h: 50, isTarget: false, owner: "Mail"),
                     StackedWindow(x: 0, y: 0, w: 200, h: 200, isTarget: true)]
        #expect(!CaptureSource.showsTarget(10, 10, stack: stack))  // Mail is on top
        #expect(CaptureSource.showsTarget(100, 100, stack: stack))
        #expect(!CaptureSource.showsTarget(300, 300, stack: stack))  // no window
    }

    /// The rows macOS 26 really returns: the Dock's window is as large as the
    /// display and above every app, so it must count only where its bar is.
    @Test func theDocksDisplaySizedWindowHidesOnlyItsBar() {
        func row(_ pid: Int32, _ name: String, layer: Int, _ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat) -> [String: Any] {
            [kCGWindowOwnerPID as String: NSNumber(value: pid), kCGWindowOwnerName as String: name, kCGWindowLayer as String: NSNumber(value: layer),
             kCGWindowAlpha as String: NSNumber(value: 1), kCGWindowNumber as String: NSNumber(value: Int(pid)),
             kCGWindowBounds as String: ["X": x, "Y": y, "Width": w, "Height": h]]
        }
        let dockRow = row(655, "Dock", layer: 20, 0, 0, 1792, 1120)
        let rows = [row(202, "Window Server", layer: 24, 0, 0, 1792, 30), dockRow, row(1909, "Claude", layer: 0, 0, 30, 1792, 1090)]
        let bar = CGRect(x: 400, y: 1055, width: 1000, height: 60)
        func stack(_ rows: [[String: Any]], target: pid_t, bar: CGRect?) -> [StackedWindow] {
            Executor.clickStack(rows, target: target, own: 1, ownClickThrough: [], ownTakingClicks: [], dock: (655, bar))
        }
        let app = stack(rows, target: 1909, bar: bar)
        #expect(CaptureSource.showsTarget(900, 500, stack: app))
        #expect(CaptureSource.showsTarget(100, 1080, stack: app))  // beside the bar
        #expect(!CaptureSource.showsTarget(900, 1080, stack: app))  // under the bar
        #expect(!CaptureSource.showsTarget(900, 10, stack: app))  // menu bar
        #expect(CaptureSource.showsTarget(900, 1080, stack: stack(rows, target: 655, bar: bar)))
        // Hidden Dock: it covers nothing. A second such window (Mission Control) still blocks.
        #expect(CaptureSource.showsTarget(900, 1080, stack: stack(rows, target: 1909, bar: nil)))
        #expect(!CaptureSource.showsTarget(900, 500, stack: stack([dockRow] + rows, target: 1909, bar: bar)))
    }

    @Test func dockStripFromTheSpaceItReserves() {
        let s = CGRect(x: 0, y: 0, width: 1792, height: 1120)
        #expect(DockBar.strip(screen: s, visible: CGRect(x: 0, y: 65, width: 1792, height: 1025), top: 1120)
            == CGRect(x: 0, y: 1055, width: 1792, height: 65))
        #expect(DockBar.strip(screen: s, visible: CGRect(x: 65, y: 0, width: 1727, height: 1090), top: 1120)
            == CGRect(x: 0, y: 0, width: 65, height: 1120))
        #expect(DockBar.strip(screen: s, visible: CGRect(x: 0, y: 0, width: 1792, height: 1090), top: 1120) == nil)
    }

    /// On the Mac running the tests: the Dock must not hide the whole display.
    @Test func liveStackDoesNotLetTheDockCoverTheDisplay() {
        guard let dock = DockBar.pid, let d = NSScreen.screens.first?.frame else { return }
        let full = Executor.liveStack(target: dock).filter { $0.isTarget && $0.w >= d.width && $0.h >= d.height }
        #expect(full.isEmpty)
    }

    @Test func dockIconsAreNumberedLastAndNeverCut() {
        func entry(_ name: String, y: Int) -> ElementEntry<Int> {
            ElementEntry(info: AXElementInfo(role: "AXButton", title: name, label: nil, placeholder: nil, id: nil, value: nil, x: 0, y: y, w: 10, h: 10),
                         actionable: true, snapshot: ElementSnapshot(role: "AXButton", name: name, frame: [0, Double(y), 10, 10], enabled: true, pid: 1), ref: 0)
        }
        let (out, cut) = ElementOrdering.numbered((0..<5).map { entry("app\($0)", y: $0 * 20) }, limit: 4, last: [entry("Chrome", y: 700), entry("Slack", y: 700)])
        #expect(out.map(\.info.title) == ["app0", "app1", "Chrome", "Slack"])
        #expect(out.map(\.info.n) == [1, 2, 3, 4] && cut)
    }

    @Test func readsRestOnlyWhileIdleInTheSameApp() {
        let now = Date()
        let last: (pid: pid_t?, next: Date) = (7, now.addingTimeInterval(1))
        #expect(abs(ClientSession.frontReadDelay(pid: 7, last: last, working: false, now: now) - 1) < 0.001)
        #expect(ClientSession.frontReadDelay(pid: 7, last: last, working: true, now: now) == 0)
        #expect(ClientSession.frontReadDelay(pid: 8, last: last, working: false, now: now) == 0)
        #expect(ClientSession.frontReadDelay(pid: 7, last: last, working: false, now: now.addingTimeInterval(2)) == 0)
    }

    @Test func elementsOfAnEarlierAppAreStaleInDrive() {
        let e = Executor(mode: .drive, poster: RecordingPoster())
        e.frontmostPID = { 42 }
        #expect(e.elementPID(listed: 42).pid == 42)
        #expect(e.elementPID(listed: 43).error == "stale_target")
        #expect(e.elementPID(listed: ProcessInfo.processInfo.processIdentifier).error == "off_target_element")
        e.dockPID = { 655 }
        #expect(e.elementPID(listed: 655).pid == 655)  // the Dock is never in front
        // Background acts in the listed app even when the user moved on.
        let b = Executor(mode: .background, poster: RecordingPoster())
        b.frontmostPID = { 42 }
        #expect(b.elementPID(listed: 43).pid == 43)
        // A target app still wins over whatever is in front.
        let t = Executor(mode: .drive, targetApp: "No such app", poster: RecordingPoster())
        t.dockPID = { 655 }
        #expect(t.elementPID(listed: 655).error == "no_target_app")
    }
}
