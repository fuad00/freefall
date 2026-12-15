import Foundation
import FreefallCore
import Testing
@testable import FreefallApp

@Suite struct ConfidenceTests {
    @Test func stepConfidenceRoundTripsAndDisplays() throws {
        var step = Step(id: "c1", line: "click 10 20", text: "Clicked", status: .done)
        step.confidence = 0.85
        #expect(step.confidenceLabel == "85% confidence")
        let data = try JSONEncoder().encode(step)
        let decoded = try JSONDecoder().decode(Step.self, from: data)
        #expect(decoded.confidence == 0.85 && decoded.confidenceLabel == "85% confidence")

        let old = #"{"id":"c0","line":"click 10 20","text":"Clicked","status":"done","ok":true,"via":""}"#
        let legacy = try JSONDecoder().decode(Step.self, from: Data(old.utf8))
        #expect(legacy.confidence == nil && legacy.confidenceLabel == nil)
        #expect(legacy.line == "click 10 20")
    }

    @MainActor @Test func actMinConfidenceDefaultsPersistsAndClamps() {
        let defaults = UserDefaults.standard
        let old = defaults.object(forKey: "actMinConfidence")
        defer {
            if let old { defaults.set(old, forKey: "actMinConfidence") }
            else { defaults.removeObject(forKey: "actMinConfidence") }
        }
        defaults.removeObject(forKey: "actMinConfidence")
        let state = AppState()
        #expect(state.actMinConfidence == 0.6)
        state.actMinConfidence = 0.4
        #expect(defaults.double(forKey: "actMinConfidence") == 0.4)
        #expect(AppState().actMinConfidence == 0.4)
        state.actMinConfidence = 2
        #expect(state.actMinConfidence == 1)
        state.actMinConfidence = -1
        #expect(state.actMinConfidence == 0)
        #expect(defaults.double(forKey: "actMinConfidence") == 0)
    }
}
