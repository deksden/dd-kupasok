import Foundation

struct KupasokAPI: Sendable {
    enum Failure: Error {
        case rejected(Int)
    }

    struct PairingCode: Decodable, Sendable {
        let code: String
        let expiresIn: Int
    }

    let server: URL
    private let session: URLSession

    init(server: URL, timeout: TimeInterval = 6) {
        self.server = server
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = timeout
        configuration.timeoutIntervalForResource = timeout + 2
        session = URLSession(configuration: configuration, delegate: RedirectGuard(), delegateQueue: nil)
    }

    func post<Response: Decodable>(_ path: String, token: String?, body: Data = Data("{}".utf8)) async throws -> Response {
        let url = path.split(separator: "/").reduce(server) { $0.appendingPathComponent(String($1)) }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        if let token { request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization") }
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = body
        let (data, response) = try await session.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200 else { throw Failure.rejected(status) }
        return try JSONDecoder().decode(Response.self, from: data)
    }

    func issuePairingCode(bridgeToken: String) async throws -> PairingCode {
        try await post("kupasok/mobile/v1/pairing/issue", token: bridgeToken)
    }
}

private final class RedirectGuard: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}
