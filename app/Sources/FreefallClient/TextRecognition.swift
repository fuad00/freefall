import CoreGraphics
import Foundation
import ImageIO
import Vision

/// One line of text found in a frame, with its box in frame pixels (origin top-left).
public struct RecognizedText: Equatable, Sendable {
    public var text: String
    public var rect: CGRect
    public init(text: String, rect: CGRect) {
        self.text = text
        self.rect = rect
    }
}

/// Test seam for on-device text recognition: tests return fixed boxes, the
/// Vision implementation reads synthetic frames without any network call.
public protocol TextRecognizing {
    func recognize(jpeg: Data, width: Int, height: Int) -> [RecognizedText]
}

public enum TextRecognition {
    public static let maxRows = 60

    /// Convert a Vision normalized box (origin bottom-left) to frame pixels (origin top-left).
    public static func frameRect(normalized box: CGRect, width: Int, height: Int) -> CGRect {
        let w = CGFloat(max(1, width)), h = CGFloat(max(1, height))
        return CGRect(x: box.minX * w, y: (1 - box.maxY) * h, width: box.width * w, height: box.height * h)
    }

    /// Clean, clamp, order and cap recognized rows. Vision already returns lines,
    /// so there is no separate word grouping.
    // ponytail: one row per Vision observation; add word-to-line merging only if a recognizer seam returns word boxes.
    public static func rows(_ items: [RecognizedText], width: Int, height: Int, limit: Int = maxRows) -> [RecognizedText] {
        let bounds = CGRect(x: 0, y: 0, width: max(1, width), height: max(1, height))
        let cleaned: [RecognizedText] = items.compactMap { item in
            let text = item.text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
            guard !text.isEmpty, item.rect.width >= 1, item.rect.height >= 1 else { return nil }
            let r = item.rect.intersection(bounds)
            guard r.width >= 1, r.height >= 1 else { return nil }
            return RecognizedText(text: text, rect: r)
        }
        let ordered = cleaned.sorted { a, b in
            let ay = Int(a.rect.midY / 8), by = Int(b.rect.midY / 8)
            return ay != by ? ay < by : a.rect.minX < b.rect.minX
        }
        return Array(ordered.prefix(max(0, limit)))
    }
}

/// Apple's Vision text recognition, on-device only.
public struct VisionTextRecognizer: TextRecognizing {
    public init() {}

    public func recognize(jpeg: Data, width: Int, height: Int) -> [RecognizedText] {
        guard let source = CGImageSourceCreateWithData(jpeg as CFData, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else { return [] }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .fast
        request.usesLanguageCorrection = false
        do {
            try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
        } catch {
            return []
        }
        let found: [RecognizedText] = (request.results ?? []).compactMap { observation in
            guard let candidate = observation.topCandidates(1).first else { return nil }
            let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty else { return nil }
            return RecognizedText(text: text, rect: TextRecognition.frameRect(normalized: observation.boundingBox, width: width, height: height))
        }
        return TextRecognition.rows(found, width: width, height: height)
    }
}
