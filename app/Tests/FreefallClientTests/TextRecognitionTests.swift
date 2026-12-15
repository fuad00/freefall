import AppKit
import CoreGraphics
import CoreText
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

private final class FakeRecognizer: TextRecognizing {
    private let lock = NSLock()
    private var _calls = 0
    let rows: [RecognizedText]
    init(_ rows: [RecognizedText]) { self.rows = rows }
    var calls: Int { lock.lock(); defer { lock.unlock() }; return _calls }
    func recognize(jpeg: Data, width: Int, height: Int) -> [RecognizedText] {
        lock.lock(); _calls += 1; lock.unlock()
        return TextRecognition.rows(rows, width: width, height: height)
    }
}

private let unitMapping = Mapping(shotW: 1000, shotH: 1000,
                                  display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1))

private func textRow(pid: Int32 = 42) -> ElementEntry<ElementTarget> {
    let (x, y, w, h) = (100, 100, 80, 20)
    let global = unitMapping.globalRect(x: x, y: y, w: w, h: h)
    let snap = ElementSnapshot(role: "text", name: "Export", frame: [Double(global.minX), Double(global.minY), Double(global.width), Double(global.height)],
                               enabled: true, pid: pid)
    let info = AXElementInfo(role: "text", label: "Export", x: x, y: y, w: w, h: h, n: 1, source: "text")
    return ElementEntry(info: info, actionable: true, snapshot: snap,
                        ref: .text(TextTarget(x: x, y: y, w: w, h: h)))
}

private func waitUntil(_ timeout: Double = 2, _ cond: @escaping () -> Bool) async {
    let end = Date().addingTimeInterval(timeout)
    while !cond() && Date() < end { try? await Task.sleep(nanoseconds: 5_000_000) }
}

@Suite struct TextRecognitionTests {
    static let visionTest = ProcessInfo.processInfo.environment["FREEFALL_VISION_TEST"] == "1"

    static func renderedJPEG(width: Int, height: Int, text: String) -> Data? {
        guard let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return nil }
        ctx.setFillColor(CGColor(gray: 1, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
        let font = CTFontCreateWithName("Helvetica-Bold" as CFString, 72, nil)
        let attr = NSAttributedString(string: text, attributes: [.font: font, .foregroundColor: NSColor.black])
        ctx.textPosition = CGPoint(x: 200, y: 400)
        CTLineDraw(CTLineCreateWithAttributedString(attr), ctx)
        guard let image = ctx.makeImage() else { return nil }
        return NSBitmapImageRep(cgImage: image).representation(using: .jpeg, properties: [.compressionFactor: 0.9])
    }

    @Test(.enabled(if: TextRecognitionTests.visionTest))
    func realVisionRecognizerFindsRenderedTextWithinBudget() throws {
        let jpeg = try #require(TextRecognitionTests.renderedJPEG(width: 1440, height: 900, text: "Export"))
        let t0 = Date()
        let rows = VisionTextRecognizer().recognize(jpeg: jpeg, width: 1440, height: 900)
        let ms = Date().timeIntervalSince(t0) * 1000
        print("real Vision on 1440x900: \(Int(ms)) ms, rows \(rows.map(\.text))")
        let export = try #require(rows.first { $0.text.localizedCaseInsensitiveContains("Export") })
        #expect(export.rect.midX > 150 && export.rect.midX < 700)
        #expect(export.rect.midY > 300 && export.rect.midY < 600)
        #expect(ms <= 300)  // brain waits 0.3 s for the element table
    }

    @Test func visionBoxesMapFromBottomLeftNormalizedToTopLeftPixels() {
        let r = TextRecognition.frameRect(normalized: CGRect(x: 0.25, y: 0.5, width: 0.5, height: 0.25), width: 1000, height: 800)
        #expect(r == CGRect(x: 250, y: 200, width: 500, height: 200))
    }

    @Test func rowsAreCleanedClampedOrderedAndCapped() {
        let rows = TextRecognition.rows([
            RecognizedText(text: "  second\n line ", rect: CGRect(x: 10, y: 80, width: 50, height: 20)),
            RecognizedText(text: "   ", rect: CGRect(x: 10, y: 10, width: 50, height: 20)),
            RecognizedText(text: "offscreen", rect: CGRect(x: 990, y: 990, width: 50, height: 20)),
            RecognizedText(text: "first", rect: CGRect(x: 90, y: 10, width: 30, height: 20)),
            RecognizedText(text: "left", rect: CGRect(x: 5, y: 10, width: 30, height: 20)),
        ], width: 100, height: 100, limit: 3)
        #expect(rows.map(\.text) == ["left", "first", "second line"])
        #expect(rows.allSatisfy { $0.rect.minX >= 0 && $0.rect.maxX <= 100 && $0.rect.minY >= 0 && $0.rect.maxY <= 100 })
    }

    @Test func textEntriesCapTextLengthAtTheElementNameLimit() {
        let entries = ElementReader.textEntries([RecognizedText(text: String(repeating: "a", count: 200),
                                                               rect: CGRect(x: 0, y: 0, width: 50, height: 20))],
                                                mapping: unitMapping, pid: 42, secureRects: [])
        #expect(entries.count == 1 && entries[0].info.label?.count == ElementContext.nameLimit)
    }

    @Test func textRowsCarryTextSourceAndGlobalMapping() {
        let rows = [RecognizedText(text: "Export", rect: CGRect(x: 100, y: 100, width: 80, height: 20))]
        let entries = ElementReader.textEntries(rows, mapping: unitMapping, pid: 42, secureRects: [])
        #expect(entries.count == 1)
        let e = entries[0]
        #expect(e.info.role == "text" && e.info.label == "Export" && e.info.source == "text")
        #expect(e.snapshot.role == "text" && e.snapshot.name == "Export" && e.snapshot.pid == 42)
        #expect(e.snapshot.center?.x == 140 && e.snapshot.center?.y == 110)
        guard case .text(let target) = e.ref else { Issue.record("not a text target"); return }
        #expect(target == TextTarget(x: 100, y: 100, w: 80, h: 20))
    }

    @Test func retinaMappingProducesACorrectClickTarget() {
        let display = DisplayGeometry(id: 1, x: 100, y: 50, widthPt: 1000, heightPt: 500, scale: 2)
        let m = Mapping(shotW: 1000, shotH: 500, display: display)
        let entries = ElementReader.textEntries([RecognizedText(text: "Export", rect: CGRect(x: 200, y: 100, width: 100, height: 20))],
                                                mapping: m, pid: 7, secureRects: [])
        let e = entries[0]
        // 1 px per point on the downscaled frame, offset by the display origin.
        #expect(e.snapshot.frame == [300, 150, 100, 20])
        #expect(e.snapshot.center?.x == 350 && e.snapshot.center?.y == 160)
    }

    @Test func secureFieldOverlapDropsRecognizedText() {
        let rows = [
            RecognizedText(text: "Password", rect: CGRect(x: 10, y: 10, width: 100, height: 20)),
            RecognizedText(text: "Export", rect: CGRect(x: 200, y: 10, width: 60, height: 20)),
        ]
        // The first box touches the global secure-field rect, the second does not.
        let entries = ElementReader.textEntries(rows, mapping: unitMapping, pid: 42,
                                                secureRects: [CGRect(x: 0, y: 0, width: 50, height: 50)])
        #expect(entries.map(\.info.label) == ["Export"])
    }

    @Test func tableAddsTextRowsWhenAXExposesFewControlsAndTimesIt() async throws {
        let app = NSRunningApplication.current
        let mapping = unitMapping
        let fake = FakeRecognizer([
            RecognizedText(text: "Export", rect: CGRect(x: 100, y: 50, width: 80, height: 20)),
            RecognizedText(text: "Cancel", rect: CGRect(x: 200, y: 100, width: 60, height: 20)),
        ])
        let (entries, _, textMs) = ElementReader.table(of: app, mapping: mapping, jpeg: Data([0xFF, 0xD8]), recognizer: fake)
        let rows = entries.filter { $0.info.source == "text" }
        #expect(rows.map(\.info.label) == ["Export", "Cancel"])
        #expect(rows.allSatisfy { $0.info.n != nil && $0.snapshot.pid == app.processIdentifier })
        #expect(fake.calls == 1)
        #expect(textMs != nil && textMs! >= 0)
    }

    @Test func textRowPressClicksCentreInDryRunDriveAndBackground() throws {
        let entry = textRow()
        guard case .text(let target) = entry.ref else { Issue.record("not a text target"); return }

        // Dry-run: plans the click at the box centre and posts nothing.
        let dry = Executor(mode: .dryRun, targetApp: "FixtureApp")
        dry.appPID = { _ in 42 }
        let d = dry.executeTextElement(.pressElement(n: 1), target: target, expected: entry.snapshot, mapping: unitMapping)
        #expect(d.ok && d.via == "dry-run" && dry.postedCount == 0)
        #expect(d.planned.map(\.kind) == [.mouseMove, .mouseDown, .mouseUp])
        #expect(d.planned[1].x == 140.5 && d.planned[1].y == 110.5)
        #expect(d.cursor == CGPoint(x: 140, y: 110))

        // Drive: system HID events, at the same centre.
        let drivePoster = RecordingPoster()
        let drive = Executor(mode: .drive, targetApp: "FixtureApp", poster: drivePoster)
        drive.appPID = { _ in 42 }
        drive.restrictClicksToTarget = false
        let dr = drive.executeTextElement(.pressElement(n: 1), target: target, expected: entry.snapshot, mapping: unitMapping)
        #expect(dr.ok && dr.via == "hid-events")
        #expect(drivePoster.log.map(\.0.kind) == [.mouseMove, .mouseDown, .mouseUp])
        #expect(drivePoster.log.allSatisfy { $0.1 == .system })
        #expect(drivePoster.log[1].0.x == 140.5 && drivePoster.log[1].0.y == 110.5)

        // Background: a per-process click to the target pid, never AX-first and never the pointer.
        let bgPoster = RecordingPoster()
        let bg = Executor(mode: .background, targetApp: "FixtureApp", poster: bgPoster)
        bg.appPID = { _ in 42 }
        let b = bg.executeTextElement(.pressElement(n: 1), target: target, expected: entry.snapshot, mapping: unitMapping)
        #expect(b.ok && b.via == "pid-events")
        #expect(bgPoster.log.map(\.0.kind) == [.mouseMove, .mouseDown, .mouseUp])
        #expect(bgPoster.log.allSatisfy { $0.1 == .process(42) })
        #expect(bgPoster.log[1].0.x == 140.5 && bgPoster.log[1].0.y == 110.5)
        #expect(bg.postedCount == 3 && bg.lastPID == 42)
    }

    @Test func textRowsRefuseOffTargetGuideAndNonPressVerbs() {
        let entry = textRow()
        guard case .text(let target) = entry.ref else { Issue.record("not a text target"); return }
        let poster = RecordingPoster()

        let wrong = Executor(mode: .background, targetApp: "FixtureApp", poster: poster)
        wrong.appPID = { _ in 7 }
        let off = wrong.executeTextElement(.pressElement(n: 1), target: target, expected: entry.snapshot, mapping: unitMapping)
        #expect(!off.ok && off.error == "off_target_element" && poster.log.isEmpty)

        let app = Executor(mode: .background, targetApp: "FixtureApp", poster: poster)
        app.appPID = { _ in 42 }
        for mode in [InputMode.background, .drive, .dryRun] {
            app.mode = mode
            let noMap = app.executeTextElement(.pressElement(n: 1), target: target, expected: entry.snapshot, mapping: nil)
            #expect(!noMap.ok && noMap.error == "no_frame_mapping")
        }
        app.mode = .background
        let typed = app.executeTextElement(.typeElement(n: 1, text: "x"), target: target, expected: entry.snapshot, mapping: unitMapping)
        #expect(!typed.ok && typed.error?.hasPrefix("bad_command") == true && poster.log.isEmpty)

        let guide = Executor(mode: .guide, targetApp: "FixtureApp", poster: RecordingPoster())
        guide.appPID = { _ in 42 }
        let refused = guide.executeTextElement(.pressElement(n: 1), target: target, expected: entry.snapshot, mapping: unitMapping)
        #expect(!refused.ok && refused.error == Executor.guideRefusal)
        let point = guide.executeTextElement(.pointElement(n: 1, label: "Export"), target: target, expected: entry.snapshot, mapping: unitMapping)
        #expect(point.ok && point.via == "overlay" && point.cursor == CGPoint(x: 140, y: 110))
        #expect(point.area == CGRect(x: 100, y: 100, width: 80, height: 20))
    }

    @MainActor @Test func sessionRunsATextRowPressAndLogsRecognition() async throws {
        let current = NSRunningApplication.current
        let name = current.bundleIdentifier ?? current.localizedName ?? ""
        guard !name.isEmpty, Apps.find(name)?.processIdentifier == current.processIdentifier else { return }

        // Recognition timing is logged with the observation clock, and the row is accepted.
        var cfg = SessionConfig()
        cfg.mode = .dryRun
        cfg.captureEnabled = false
        cfg.targetApp = name
        let fake = FakeRecognizer([RecognizedText(text: "Export", rect: CGRect(x: 100, y: 100, width: 80, height: 20))])
        cfg.textRecognizer = fake
        let s = ClientSession(config: cfg)
        var logs: [String] = []
        s.events.log = { logs.append($0) }
        s.refreshElements(seq: 1, mapping: unitMapping, jpeg: Data([0xFF, 0xD8]))
        await waitUntil { !s.elementReads.isEmpty }
        #expect(fake.calls == 1)
        #expect(logs.contains { $0.contains("text recognition:") && $0.contains("observation clock") })

        // The off switch skips recognition entirely.
        var off = cfg
        off.textRecognitionEnabled = false
        let fakeOff = FakeRecognizer([RecognizedText(text: "Export", rect: CGRect(x: 100, y: 100, width: 80, height: 20))])
        off.textRecognizer = fakeOff
        let s2 = ClientSession(config: off)
        s2.refreshElements(seq: 1, mapping: unitMapping, jpeg: Data([0xFF, 0xD8]))
        await waitUntil { !s2.elementReads.isEmpty }
        #expect(fakeOff.calls == 0)

        // runElement dispatches a text row to the executor's text path.
        s.latest = unitMapping
        let entry = textRow(pid: current.processIdentifier)
        let table = s.tables.add([entry])
        var done: [ExecOutcome] = []
        s.events.commandDone = { _, out in done.append(out) }
        s.queue = [WireCommand(cmdID: "c1", line: "press #1", frameSeq: nil, mode: "dry-run",
                               element: .init(table: table, n: 1))]
        s.pump()
        await waitUntil { !done.isEmpty }
        let first = try #require(done.first)
        #expect(first.ok && first.via == "dry-run" && first.observed["source"] == "text")
        #expect(first.planned.contains { $0.kind == .mouseDown && $0.x == 140.5 && $0.y == 110.5 })
    }
}

@Test func fullDisplayOverlayRequiresPositiveSystemHit() {
    let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 600, heightPt: 400, scale: 2)
    let app = StackedWindow(x: 10, y: 20, w: 550, h: 360, isTarget: true)
    let overlay = StackedWindow(x: 0, y: 0, w: 600, h: 400, isTarget: false)
    let banner = StackedWindow(x: 0, y: 0, w: 420, h: 90, isTarget: false)
    func visible(_ windows: [StackedWindow], _ pid: pid_t?) -> Bool {
        ElementReader.visibleAt(30, 40, stack: windows, display: display, target: 7) { _ in pid }
    }
    #expect(visible([app], nil))
    #expect(visible([overlay, app], 7))
    #expect(!visible([overlay, app], nil))
    #expect(!visible([overlay, app], 8))
    #expect(!visible([banner, app], 7))
    #expect(!visible([overlay], 7))
}
