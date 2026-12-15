import Foundation
import Testing
@testable import FreefallClient

struct PhraseDetectorTests {
    let quiet = Data(count: 1920)
    let loud = PCMChunker.littleEndian(Array(repeating: 1200, count: 960))

    @Test func shortNoiseAndIncompleteBuffersAreDiscarded() {
        var gate = PhraseDetector()
        #expect(gate.push(Data(count: 2)) == nil)
        for _ in 0..<4 { #expect(gate.push(loud) == nil) }
        for _ in 0..<80 { #expect(gate.push(quiet) == nil) }
    }

    @Test func twoPhrasesWithAnInternalPause() {
        var gate = PhraseDetector()
        for _ in 0..<2 {
            for _ in 0..<8 { #expect(gate.push(quiet) == nil) }
            for _ in 0..<10 { #expect(gate.push(loud) == nil) }
            for _ in 0..<15 { #expect(gate.push(quiet) == nil) }
            for _ in 0..<10 { #expect(gate.push(loud) == nil) }
            for _ in 0..<24 { #expect(gate.push(quiet) == nil) }
            #expect(gate.push(quiet)?.count == 124800)
        }
    }

    @Test func overlongInputIsNeverSplitIntoCommands() {
        var gate = PhraseDetector()
        for _ in 0..<1200 { #expect(gate.push(loud) == nil) }
        for _ in 0..<30 { #expect(gate.push(quiet) == nil) }
        for _ in 0..<9 { _ = gate.push(loud) }
        for _ in 0..<24 { _ = gate.push(quiet) }
        #expect(gate.push(quiet) != nil)
    }
}
