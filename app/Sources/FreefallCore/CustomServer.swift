import Foundation

/// One OpenAI-compatible service. Only the URL and model go in preferences.
public struct CustomServer: Sendable, Equatable {
    public static let name = "Custom"
    public static let modelKey = "OPENAI_COMPATIBLE_API_KEY"
    public static let speechKey = "REMOTE_STT_API_KEY"

    public enum Service: String, CaseIterable, Sendable {
        case llm = "LLM", stt = "STT"

        public var preference: String { "custom" + rawValue }
        public var key: String { self == .llm ? CustomServer.modelKey : CustomServer.speechKey }
        public var route: String { self == .llm ? "/chat/completions" : "/audio/transcriptions" }
        var prefix: String { self == .llm ? "FREEFALL_OPENAI_COMPATIBLE" : "FREEFALL_REMOTE_STT" }
    }

    public let service: Service
    public let baseURL: String
    public let model: String
    public let recipient: String
    public let insecure: Bool

    public struct Address: Sendable {
        let baseURL: String
        let recipient: String
        let insecure: Bool
    }

    public static func address(_ endpoint: String, for service: Service) -> Address? {
        let raw = endpoint.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.contains("\\"), let url = URLComponents(string: raw, encodingInvalidCharacters: false),
              let scheme = url.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host = url.host?.lowercased(), !host.isEmpty, url.percentEncodedHost?.contains("%") == false,
              url.user == nil, url.password == nil, url.query == nil, url.fragment == nil,
              url.port.map({ (1...65535).contains($0) }) ?? true,
              let authority = raw.components(separatedBy: "://").dropFirst().first?.split(separator: "/").first,
              !authority.hasSuffix(":") else { return nil }
        let port = url.port.flatMap { ($0 == (scheme == "https" ? 443 : 80)) ? nil : $0 }
        let address = host + (port.map { ":\($0)" } ?? "")
        var path = url.percentEncodedPath
        while path.hasSuffix("/") { path.removeLast() }
        if path.hasSuffix(service.route) { path.removeLast(service.route.count) }
        guard !Service.allCases.contains(where: { path.hasSuffix($0.route) }) else { return nil }
        return Address(baseURL: scheme + "://" + address + path,
                       recipient: scheme == "http" ? "http://" + address : address,
                       insecure: scheme == "http" && !Disclosure.isLoopback(host: host))
    }

    public init?(service: Service, endpoint: String, model: String) {
        let id = model.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !id.isEmpty, id.rangeOfCharacter(from: .controlCharacters) == nil,
              let url = Self.address(endpoint, for: service) else { return nil }
        self.service = service
        self.baseURL = url.baseURL
        self.model = id
        self.recipient = url.recipient
        self.insecure = url.insecure
    }

    public static func load(_ service: Service, from store: UserDefaults) -> Self? {
        guard let settings = store.dictionary(forKey: service.preference) as? [String: String],
              let url = settings["baseURL"], let model = settings["model"] else { return nil }
        return Self(service: service, endpoint: url, model: model)
    }

    public func persist(in store: UserDefaults) {
        store.set(["baseURL": baseURL, "model": model], forKey: service.preference)
    }

    /// Never reuse a token for another service or base URL.
    public var account: String { service.key + "@" + baseURL }

    public var environment: [String: String] {
        var env = [service.prefix + "_BASE_URL": baseURL]
        if insecure { env[service.prefix + "_ALLOW_HTTP"] = baseURL }
        return env
    }
}
