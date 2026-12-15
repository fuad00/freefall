import Foundation
import Testing
@testable import FreefallCore

@Suite struct ConfidenceProtocolTests {
    @Test func inputRequiresExactForegroundName() throws {
        let data = Data(#"{"cmd_id":"x","line":"press cmd+w","required_frontmost":"Google Chrome"}"#.utf8)
        let cmd = try JSONDecoder().decode(WireCommand.self, from: data)
        #expect(cmd.permitsFocus("Google Chrome"))
        #expect(!cmd.permitsFocus("Google Chrome Canary"))
        #expect(!cmd.permitsFocus("Finder"))
        #expect(!cmd.permitsFocus(nil))
    }

    @Test func sessionCreateEncodesActMinConfidenceOnlyWhenSet() throws {
        let display = DisplayInfo(id: 1, widthPt: 10, heightPt: 10, scale: 2, originX: 0, originY: 0)
        let set = SessionCreate(displays: [display], mode: .background, inputBackend: "ax+pid", actMinConfidence: 0.4)
        let obj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(set)) as? [String: Any]
        #expect(obj?["act_min_confidence"] as? Double == 0.4)

        let unset = SessionCreate(displays: [display], mode: .background, inputBackend: "ax+pid")
        let plain = try JSONSerialization.jsonObject(with: JSONEncoder().encode(unset)) as? [String: Any]
        #expect(plain?["act_min_confidence"] == nil)
    }

    @Test func clockReportDecodesConfidence() throws {
        let env = try Envelope.decode(#"{"type":"clock.report","id":"e","session":"s","ts":1,"data":{"cmd_id":"c1","confidence":0.85}}"#)
        let report = try env.payload(ClockReport.self)
        #expect(report.cmd_id == "c1" && report.confidence == 0.85)

        let old = try Envelope.decode(#"{"type":"clock.report","id":"e","session":"s","ts":1,"data":{"cmd_id":"c2","obs":1.0}}"#)
        #expect(try old.payload(ClockReport.self).confidence == nil)
    }
}
