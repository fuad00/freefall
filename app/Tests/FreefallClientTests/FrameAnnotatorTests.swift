import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Set-of-Mark frame annotation: tags are drawn onto a copy, never on screen,
/// and never over secure fields. Everything here is synthetic and offline.
@Suite struct FrameAnnotatorTests {
    static func image(width: Int, height: Int, fill: (UInt8, UInt8, UInt8) = (245, 245, 245)) -> CGImage {
        var px = [UInt8](repeating: 0, count: width * height * 4)
        for i in 0..<(width * height) {
            px[i * 4] = fill.0
            px[i * 4 + 1] = fill.1
            px[i * 4 + 2] = fill.2
            px[i * 4 + 3] = 255
        }
        return CGImage(
            width: width, height: height, bitsPerComponent: 8, bitsPerPixel: 32, bytesPerRow: width * 4,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGBitmapInfo(rawValue: CGImageAlphaInfo.noneSkipLast.rawValue),
            provider: CGDataProvider(data: Data(px) as CFData)!, decode: nil, shouldInterpolate: false,
            intent: .defaultIntent
        )!
    }

    static func rgba(_ img: CGImage) -> [UInt8] {
        var out = [UInt8](repeating: 0, count: img.width * img.height * 4)
        let ctx = CGContext(
            data: &out, width: img.width, height: img.height, bitsPerComponent: 8, bytesPerRow: img.width * 4,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
        )!
        ctx.draw(img, in: CGRect(x: 0, y: 0, width: img.width, height: img.height))
        return out
    }

    static func elements() -> [AXElementInfo] {
        [
            AXElementInfo(role: "AXButton", title: "One", x: 10, y: 12, w: 40, h: 20, n: 1),
            AXElementInfo(role: "AXTextField", title: "Two", x: 80, y: 12, w: 60, h: 24, n: 2),
            AXElementInfo(role: "AXButton", title: "Three", x: 20, y: 80, w: 50, h: 20, n: 3),
        ]
    }

    @Test func annotatesThreeElementsAndLeavesOtherPixelsIdentical() throws {
        let w = 200, h = 130
        let original = Self.image(width: w, height: h)
        let els = Self.elements()
        let placements = FrameAnnotator.placements(elements: els, frameSize: CGSize(width: w, height: h))
        #expect(placements.map(\.n) == [1, 2, 3])
        let annotated = try #require(FrameAnnotator.annotate(original, elements: els))
        let before = Self.rgba(original), after = Self.rgba(annotated)
        #expect(before != after)
        func tagPixels(_ px: [UInt8], _ rect: CGRect) -> [UInt8] {
            var out: [UInt8] = []
            for y in Int(rect.minY)..<Int(rect.maxY) {
                for x in Int(rect.minX)..<Int(rect.maxX) {
                    let i = (y * w + x) * 4
                    out.append(contentsOf: px[i..<(i + 3)])
                }
            }
            return out
        }
        var darkPixels = 0
        for p in placements {
            var changed = 0
            for y in Int(p.rect.minY)..<Int(p.rect.maxY) {
                for x in Int(p.rect.minX)..<Int(p.rect.maxX) {
                    let i = (y * w + x) * 4
                    if before[i] != after[i] || before[i + 1] != after[i + 1] || before[i + 2] != after[i + 2] {
                        changed += 1
                        if after[i] < 80 && after[i + 1] < 80 && after[i + 2] < 80 { darkPixels += 1 }
                    }
                }
            }
            #expect(changed > 0, "tag \(p.n) drew no pixels at \(p.rect)")
        }
        #expect(darkPixels > 0)  // high-contrast dark digits/border on the bright tag
        // Different numbers draw different pixels (the digit itself is rendered).
        #expect(tagPixels(after, placements[0].rect) != tagPixels(after, placements[1].rect))
        // Every pixel outside the tag rectangles is byte-for-byte unchanged.
        var unexpected = 0
        for y in 0..<h {
            for x in 0..<w {
                let pt = CGPoint(x: CGFloat(x) + 0.5, y: CGFloat(y) + 0.5)
                if placements.contains(where: { $0.rect.contains(pt) }) { continue }
                let i = (y * w + x) * 4
                if before[i] != after[i] || before[i + 1] != after[i + 1] || before[i + 2] != after[i + 2]
                    || before[i + 3] != after[i + 3]
                {
                    unexpected += 1
                }
            }
        }
        #expect(unexpected == 0)
        // The JPEG path returns new bytes when tags were drawn and nil when none.
        let jpeg = try #require(FrameAnnotator.jpeg(original, quality: 0.8))
        let marked = try #require(FrameAnnotator.annotate(jpeg: jpeg, elements: els, quality: 0.8))
        #expect(marked != jpeg)
        #expect(FrameAnnotator.annotate(jpeg: jpeg, elements: [], quality: 0.8) == nil)
    }

    @Test func marksOffSendsOriginalBytesUnchanged() throws {
        let w = 200, h = 130
        let original = Self.image(width: w, height: h)
        let jpeg = try #require(FrameAnnotator.jpeg(original, quality: 0.8))
        let info = AXElementInfo(role: "AXButton", title: "Search", x: 20, y: 20, w: 60, h: 24, n: 1)
        let snap = ElementSnapshot(role: "AXButton", name: "Search", frame: [20, 20, 60, 24], enabled: true, pid: 1)
        let entry = ElementEntry(info: info, actionable: true, snapshot: snap, ref: ElementTarget.ax(AXNode.systemWide))
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: Double(w), heightPt: Double(h), scale: 1)
        let frame = CapturedFrame(jpeg: jpeg, seq: 1, ts: 1, width: w, height: h, display: display,
                                  changedRect: [0, 0, w, h], cropped: false, windows: nil, image: original)
        let s = ClientSession(config: SessionConfig())
        s.lastTable = (id: "e1", entries: [entry], size: [w, h])

        // Default (marks disabled): original bytes and no marks field.
        let off = s.outgoingFrame(frame)
        #expect(off.jpeg == jpeg && off.meta.marks == nil)
        let offJSON = try JSONSerialization.jsonObject(with: JSONEncoder().encode(off.meta)) as? [String: Any]
        #expect(offJSON?["marks"] == nil)

        // Brain enabled marks and a matching table exists: tags are drawn and flagged.
        s.marksEnabled = true
        s.frontRead = (-1, .distantPast)
        #expect(s.outgoingFrame(frame).meta.marks == nil)
        s.frontRead = (Apps.frontmost?.processIdentifier, .distantPast)
        let on = s.outgoingFrame(frame)
        #expect(on.jpeg != jpeg && on.meta.marks == true)

        // Enabled but no matching table: still byte-for-byte unchanged.
        s.lastTable = (id: "e2", entries: [entry], size: [w + 1, h])
        let noMatch = s.outgoingFrame(frame)
        #expect(noMatch.jpeg == jpeg && noMatch.meta.marks == nil)
    }

    @Test func skipsTinyAndUnnumberedElements() {
        let els = [
            AXElementInfo(role: "AXButton", title: "tiny-w", x: 10, y: 10, w: 7, h: 20, n: 1),
            AXElementInfo(role: "AXButton", title: "tiny-h", x: 10, y: 40, w: 20, h: 7, n: 2),
            AXElementInfo(role: "AXButton", title: "no-id", x: 10, y: 70, w: 30, h: 20),
            AXElementInfo(role: "AXSecureTextField", title: "pw", x: 10, y: 100, w: 60, h: 24, n: 3),
        ]
        let placements = FrameAnnotator.placements(elements: els, frameSize: CGSize(width: 200, height: 160))
        #expect(placements.isEmpty)
    }

    @Test func avoidsOverlappingTags() {
        let els = [
            AXElementInfo(role: "AXButton", title: "A", x: 60, y: 40, w: 40, h: 20, n: 1),
            AXElementInfo(role: "AXButton", title: "B", x: 60, y: 40, w: 40, h: 20, n: 2),
            AXElementInfo(role: "AXButton", title: "C", x: 62, y: 42, w: 40, h: 20, n: 3),
        ]
        let placements = FrameAnnotator.placements(elements: els, frameSize: CGSize(width: 220, height: 140))
        #expect(placements.map(\.n) == [1, 2, 3])
        for i in placements.indices {
            for j in placements.indices where j > i {
                #expect(!placements[i].rect.intersects(placements[j].rect))
            }
        }
    }

    @Test func neverCoversSecureRects() {
        let secure = CGRect(x: 0, y: 0, width: 100, height: 120)
        let els = [
            AXElementInfo(role: "AXButton", title: "near", x: 40, y: 30, w: 50, h: 20, n: 1),
            AXElementInfo(role: "AXButton", title: "outside", x: 140, y: 30, w: 50, h: 20, n: 2),
        ]
        let placements = FrameAnnotator.placements(
            elements: els, frameSize: CGSize(width: 220, height: 140), secureRects: [secure]
        )
        #expect(placements.map(\.n).contains(2))  // the element outside the secure field is tagged
        for p in placements { #expect(!p.rect.intersects(secure)) }
        // A secure rect covering the whole frame leaves nowhere safe to draw.
        let none = FrameAnnotator.placements(
            elements: els, frameSize: CGSize(width: 220, height: 140), secureRects: [CGRect(x: 0, y: 0, width: 220, height: 140)]
        )
        #expect(none.isEmpty)
    }
}
