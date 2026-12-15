import CoreGraphics
import CoreText
import Foundation
import FreefallCore
import ImageIO
import UniformTypeIdentifiers

/// Draws compact, high-contrast numbered Set-of-Mark tags (`1`, `2`, ...)
/// onto a copy of a frame so the model can match a tag to the element table's
/// `#N` ids. Pure and offline: it never touches the user's screen.
public enum FrameAnnotator {
    public struct Placement: Equatable, Sendable {
        public var n: Int
        /// Tag rectangle in frame pixels, origin top-left.
        public var rect: CGRect

        public init(n: Int, rect: CGRect) {
            self.n = n
            self.rect = rect
        }
    }

    /// Elements smaller than this (either side) are too tiny to tag safely.
    public static let minElementSize: CGFloat = 8
    public static let tagHeight: CGFloat = 14
    static let fontSize: CGFloat = 10

    public static func tagSize(for n: Int) -> CGSize {
        let digits = max(1, String(n).count)
        let width = max(tagHeight, CGFloat(8 + digits * 6))
        return CGSize(width: width, height: tagHeight)
    }

    /// Decide where each eligible element's tag goes, in frame pixels.
    ///
    /// Skips elements without an `n` id, tiny elements, and secure fields.
    /// Tries anchor corners (and small nudges) so no two tags overlap and no
    /// tag intersects any `secureRects` rectangle; an element with no safe
    /// placement is skipped cleanly.
    public static func placements(elements: [AXElementInfo], frameSize: CGSize, secureRects: [CGRect] = []) -> [Placement] {
        let frame = CGRect(origin: .zero, size: frameSize)
        guard frame.width > 0, frame.height > 0 else { return [] }
        let safe = secureRects.filter { $0.width > 0 && $0.height > 0 && !$0.isNull }
        var placed: [Placement] = []
        for el in elements {
            guard let n = el.n, n > 0 else { continue }
            guard CGFloat(el.w) >= minElementSize, CGFloat(el.h) >= minElementSize else { continue }
            let role = el.role.lowercased()
            if role.contains("securetextfield") || role.contains("securetextarea") { continue }
            let elementRect = CGRect(x: CGFloat(el.x), y: CGFloat(el.y), width: CGFloat(el.w), height: CGFloat(el.h))
            guard elementRect.intersects(frame) else { continue }
            let size = tagSize(for: n)
            let options = candidateRects(for: elementRect, tag: size, frame: frame)
            if let rect = options.first(where: { candidate in
                frame.contains(candidate)
                    && !placed.contains { $0.rect.intersects(candidate) }
                    && !safe.contains { $0.intersects(candidate) }
            }) {
                placed.append(Placement(n: n, rect: rect))
            }
        }
        return placed
    }

    private static func candidateRects(for element: CGRect, tag: CGSize, frame: CGRect) -> [CGRect] {
        guard tag.width <= frame.width, tag.height <= frame.height else { return [] }
        let gap: CGFloat = 1
        let anchors: [CGPoint] = [
            CGPoint(x: element.minX, y: element.minY - tag.height),              // above-left
            CGPoint(x: element.maxX - tag.width, y: element.minY - tag.height),  // above-right
            CGPoint(x: element.minX, y: element.maxY),                           // below-left
            CGPoint(x: element.maxX - tag.width, y: element.maxY),               // below-right
            CGPoint(x: element.minX + gap, y: element.minY + gap),               // inside top-left
            CGPoint(x: element.maxX - tag.width - gap, y: element.minY + gap),   // inside top-right
            CGPoint(x: element.minX + gap, y: element.maxY - tag.height - gap),  // inside bottom-left
            CGPoint(x: element.maxX - tag.width - gap, y: element.maxY - tag.height - gap),  // inside bottom-right
        ]
        var out: [CGRect] = []
        var seen = Set<String>()
        func add(_ p: CGPoint) {
            let x = min(max(p.x, frame.minX), max(frame.minX, frame.maxX - tag.width))
            let y = min(max(p.y, frame.minY), max(frame.minY, frame.maxY - tag.height))
            let rect = CGRect(x: x.rounded(), y: y.rounded(), width: tag.width, height: tag.height)
            let key = "\(Int(rect.minX)),\(Int(rect.minY))"
            if seen.insert(key).inserted { out.append(rect) }
        }
        for a in anchors {
            add(a)
            for step in 1...3 {
                let dx = CGFloat(step) * (tag.width + gap)
                let dy = CGFloat(step) * (tag.height + gap)
                add(CGPoint(x: a.x - dx, y: a.y))
                add(CGPoint(x: a.x + dx, y: a.y))
                add(CGPoint(x: a.x, y: a.y - dy))
                add(CGPoint(x: a.x, y: a.y + dy))
            }
        }
        return out
    }

    /// Draw the tags onto a new image; unchanged areas are copied pixel for
    /// pixel. Returns nil when no tag can be placed.
    public static func annotate(_ image: CGImage, elements: [AXElementInfo], secureRects: [CGRect] = []) -> CGImage? {
        let size = CGSize(width: image.width, height: image.height)
        let tags = placements(elements: elements, frameSize: size, secureRects: secureRects)
        guard !tags.isEmpty else { return nil }
        let space = image.colorSpace ?? CGColorSpaceCreateDeviceRGB()
        let alpha: CGImageAlphaInfo = image.alphaInfo == .noneSkipLast ? .noneSkipLast : .premultipliedLast
        let info = CGBitmapInfo(rawValue: alpha.rawValue)
        guard let ctx = CGContext(data: nil, width: image.width, height: image.height, bitsPerComponent: 8,
                                  bytesPerRow: image.width * 4, space: space, bitmapInfo: info.rawValue) else { return nil }
        ctx.interpolationQuality = .none
        ctx.draw(image, in: CGRect(origin: .zero, size: size))
        for tag in tags { draw(tag, in: ctx, imageHeight: image.height) }
        return ctx.makeImage()
    }

    /// Decode, annotate and re-encode a JPEG. Returns nil when nothing was
    /// drawn (the caller keeps its original bytes).
    public static func annotate(jpeg: Data, elements: [AXElementInfo], secureRects: [CGRect] = [],
                                quality: Double = 0.7) -> Data? {
        guard let src = CGImageSourceCreateWithData(jpeg as CFData, nil),
              let image = CGImageSourceCreateImageAtIndex(src, 0, nil),
              let marked = annotate(image, elements: elements, secureRects: secureRects) else { return nil }
        return self.jpeg(marked, quality: quality)
    }

    public static func jpeg(_ image: CGImage, quality: Double = 0.7) -> Data? {
        let data = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
        CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        return CGImageDestinationFinalize(dest) ? data as Data : nil
    }

    private static func draw(_ placement: Placement, in ctx: CGContext, imageHeight: Int) {
        // Frame pixels use a top-left origin; the bitmap context is bottom-left.
        let rect = CGRect(x: placement.rect.minX, y: CGFloat(imageHeight) - placement.rect.minY - placement.rect.height,
                          width: placement.rect.width, height: placement.rect.height)
        ctx.saveGState()
        ctx.clip(to: rect)  // never touch a pixel outside the tag rectangle
        let path = CGPath(roundedRect: rect, cornerWidth: 3, cornerHeight: 3, transform: nil)
        ctx.addPath(path)
        ctx.setFillColor(CGColor(red: 1.0, green: 0.86, blue: 0.0, alpha: 1.0))
        ctx.fillPath()
        ctx.addPath(path)
        ctx.setStrokeColor(CGColor(gray: 0.0, alpha: 1.0))
        ctx.setLineWidth(1)
        ctx.strokePath()

        let font = CTFontCreateWithName("HelveticaNeue-Bold" as CFString, fontSize, nil)
        let attrs: [CFString: Any] = [
            kCTFontAttributeName: font,
            kCTForegroundColorAttributeName: CGColor(gray: 0.0, alpha: 1.0),
        ]
        guard let attrString = CFAttributedStringCreate(nil, "\(placement.n)" as CFString, attrs as CFDictionary) else {
            ctx.restoreGState()
            return
        }
        let line = CTLineCreateWithAttributedString(attrString)
        let bounds = CTLineGetBoundsWithOptions(line, .useOpticalBounds)
        let tx = rect.midX - bounds.width / 2 - bounds.minX
        let ty = rect.midY - bounds.height / 2 - bounds.minY
        ctx.textMatrix = .identity
        ctx.textPosition = CGPoint(x: tx, y: ty)
        CTLineDraw(line, ctx)
        ctx.restoreGState()
    }
}
