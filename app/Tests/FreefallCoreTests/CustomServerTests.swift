import Foundation
import Testing
@testable import FreefallCore

@Suite struct CustomServerTests {
    @Test func basesAndCompleteRoutes() throws {
        let model = try #require(CustomServer(service: .llm, endpoint: " HTTPS://Vision.Example:443/v1/chat/completions/ ", model: " x "))
        let speech = try #require(CustomServer(service: .stt, endpoint: "http://[::1]:9288/asr/v2/audio/transcriptions", model: "y"))
        #expect(model.baseURL == "https://vision.example/v1")
        #expect(model.recipient == "vision.example")
        #expect(model.model == "x")
        #expect(model.environment == ["FREEFALL_OPENAI_COMPATIBLE_BASE_URL": model.baseURL])
        #expect(speech.baseURL == "http://[::1]:9288/asr/v2")
        #expect(!speech.insecure)
        #expect(speech.environment == ["FREEFALL_REMOTE_STT_BASE_URL": speech.baseURL])
        let http = try #require(CustomServer(service: .stt, endpoint: "http://speech.example:9000/foo/", model: "abc"))
        #expect(http.insecure && http.recipient == "http://speech.example:9000")
        #expect(http.environment["FREEFALL_REMOTE_STT_ALLOW_HTTP"] == "http://speech.example:9000/foo")
    }

    @Test func credentialsAreScopedByServiceAndBaseURL() throws {
        let model = try #require(CustomServer(service: .llm, endpoint: "https://server.example/v1", model: "x"))
        let renamed = try #require(CustomServer(service: .llm, endpoint: "https://server.example:443/v1/chat/completions", model: "y"))
        let speech = try #require(CustomServer(service: .stt, endpoint: model.baseURL, model: "x"))
        let other = try #require(CustomServer(service: .llm, endpoint: "https://server.example/v2", model: "x"))
        #expect(model.account == renamed.account)
        #expect(model.account != speech.account)
        #expect(model.account != other.account)
    }

    @Test func invalidAddresses() {
        for address in ["", "a", "https://", "http://:80", "http://a:", "ftp://host", "wss://host",
                        "https://a@host", "http://a:b@host", "https://x/?credential=value", "https://x/#fragment",
                        "http://x:70000", "http://x:0", "http://h ost", "https://host/v1/audio/transcriptions"] {
            #expect(CustomServer(service: .llm, endpoint: address, model: "abc") == nil, "\(address)")
        }
        #expect(CustomServer(service: .stt, endpoint: "https://host", model: " ") == nil)
        #expect(CustomServer(service: .llm, endpoint: "https://host", model: "first\nsecond") == nil)
    }
}
