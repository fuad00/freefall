import Foundation

/// OpenAI-compatible model catalog. Model identifiers are opaque, including slashes and colons.
public enum CustomModels {
    struct Page: Decodable {
        struct Model: Decodable { let id: String? }
        let data: [Model]
    }

    public static func ids(_ data: Data) throws -> [String] {
        let models = try JSONDecoder().decode(Page.self, from: data)
        var seen = Set<String>()
        return models.data.compactMap { entry in
            guard let id = entry.id?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !id.isEmpty, !id.contains(where: { $0.isNewline }), seen.insert(id).inserted else { return nil }
            return id
        }
    }

    public static func request(base: String, key: String?) -> URLRequest? {
        guard let valid = BrainLaunch.compatibleURL(base), let url = URL(string: valid) else { return nil }
        var request = URLRequest(url: url.appendingPathComponent("models"), timeoutInterval: 12)
        if let key, !key.isEmpty { request.setValue("Bearer " + key, forHTTPHeaderField: "Authorization") }
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        return request
    }

    private final class NoRedirect: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask,
                        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                        completionHandler: @escaping (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }

    public static func fetch(_ request: URLRequest) async throws -> [String] {
        let session = URLSession(configuration: .ephemeral, delegate: NoRedirect(), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let (data, response) = try await session.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200 else {
            let message = [401, 403].contains(status) ? "Check your Custom API key." : "Models unavailable (HTTP \(status))."
            throw NSError(domain: "CustomModels", code: status, userInfo: [NSLocalizedDescriptionKey: message])
        }
        return try ids(data)
    }
}
