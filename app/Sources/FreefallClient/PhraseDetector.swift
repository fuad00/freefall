import Foundation

/// Segments MicStreamer’s 40 ms PCM16 frames before they reach the local brain.
public struct PhraseDetector {
    public init() {}
    private var lead: [Data] = []
    private var speech = Data()
    private var loud = 0
    private var quiet = 0
    private var floor = 0.0015
    private var overflow = false

    public mutating func push(_ chunk: Data) -> Data? {
        guard chunk.count == 1920 else { return nil }
        let power = chunk.withUnsafeBytes { bytes -> Double in
            var sum = 0.0
            for i in stride(from: 0, to: bytes.count, by: 2) {
                let value = Double(Int16(littleEndian: bytes.loadUnaligned(fromByteOffset: i, as: Int16.self))) / 32768
                sum += value * value
            }
            return (sum / 960).squareRoot()
        }
        let voiced = power > max(0.006, floor * (speech.isEmpty ? 3.0 : 2.0))
        quiet = voiced ? 0 : quiet + 1
        if overflow {
            if quiet >= 25 { self = PhraseDetector() }
            return nil
        }
        if speech.isEmpty {
            lead.append(chunk)
            if lead.count > 8 { lead.removeFirst() }
            if !voiced { floor = 0.95 * floor + 0.05 * power }
            loud = voiced ? loud + 1 : 0
            guard loud >= 3 else { return nil }
            for frame in lead { speech.append(frame) }
            lead.removeAll()
        } else {
            speech.append(chunk)
            if voiced { loud += 1 }
        }
        // Never execute a truncated command when a long noise or monologue exceeds the limit.
        if speech.count > 48_000 * 45 {
            speech.removeAll()
            overflow = true
            return nil
        }
        guard quiet >= 25 else { return nil }
        defer { speech = Data(); loud = 0; quiet = 0 }
        return loud >= 6 ? speech : nil
    }
}
