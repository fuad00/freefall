import Foundation
import Testing
@testable import FreefallCore

@Suite struct CustomModelsTests {
    @Test func modelIDs() throws {
        let data = Data(#"{"data":[{"id":" a/b:8 "},{"id":"b"},{"id":"a/b:8"},{},{"id":" "}]}"#.utf8)
        #expect(try CustomModels.ids(data) == ["a/b:8", "b"])
        #expect(try CustomModels.ids(Data(#"{"data":[]}"#.utf8)).isEmpty)
        #expect(throws: DecodingError.self) { try CustomModels.ids(Data("{}".utf8)) }
    }

    @Test func modelEndpoint() throws {
        let request = try #require(CustomModels.request(base: "https://example.org/proxy/v1/", key: "test"))
        #expect(request.url?.absoluteString == "https://example.org/proxy/v1/models")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer test")
        let local = try #require(CustomModels.request(base: "http://localhost:1234/v1", key: ""))
        #expect(local.value(forHTTPHeaderField: "Authorization") == nil)
        #expect(CustomModels.request(base: "http://example.org/v1", key: "test") == nil)
        #expect(CustomModels.request(base: "https://a@b.example/v1", key: "test") == nil)
    }
}
