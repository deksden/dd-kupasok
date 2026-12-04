import Foundation

struct MobileAPI: Sendable {
    struct Group: Codable, Identifiable, Sendable {
        let id: String
        let name: String
        let light: String
        let dark: String
    }

    struct Label: Codable, Sendable {
        let raw: String
        let title: String
        let quantity: String?
        let note: String?
        let detail: String?
        let groupID: String
        let pending: Bool?
    }

    struct Catalog: Codable, Sendable {
        let groups: [Group]
        let revision: String
    }

    struct Classification: Decodable, Sendable {
        let items: [Label]
        let revision: String
    }

    private struct Code: Encodable { let code: String }
    private struct Pairing: Decodable { let token: String }
    private struct Titles: Encodable {
        let titles: [String]
        let rightColumnDetail = true
    }
    private struct Logout: Decodable { let ok: Bool }

    let transport: KupasokAPI
    private let prefix = "kupasok/mobile/v1/"

    func pair(code: String) async throws -> String {
        let pairing: Pairing = try await transport.post(prefix + "pairing/redeem", token: nil,
                                                       body: JSONEncoder().encode(Code(code: code)))
        return pairing.token
    }

    func catalog(token: String) async throws -> Catalog {
        try await transport.post(prefix + "groups", token: token)
    }

    func classify(titles: [String], token: String) async throws -> Classification {
        try await transport.post(prefix + "classify", token: token, body: JSONEncoder().encode(Titles(titles: titles)))
    }

    func logout(token: String) async throws {
        let _: Logout = try await transport.post(prefix + "logout", token: token)
    }
}
