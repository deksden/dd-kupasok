import Foundation

struct ListSyncStatus: Decodable, Sendable {
    let icloudAt: TimeInterval?
    let aliceEnabled: Bool
    let aliceReadAt: TimeInterval?
    let aliceComparedAt: TimeInterval?
    let aliceFailedAt: TimeInterval?
    let waitingForICloud: Int
    let waitingForAlice: Int
    let aliceLocalOnlyCount: Int?
    let aliceLocalOnlyTitles: [String]?
    let aliceComparisonCount: Int?
    let needsAliceComparison: Bool
}

struct MobileAPI: Sendable {
    struct SyncResult: Decodable, Sendable {
        let id: String
        let phase: String
        let syncStatus: ListSyncStatus?

        var isRunning: Bool { ["icloud", "ready", "running", "apply"].contains(phase) }

        var message: String {
            switch phase {
            case "done" where (syncStatus?.aliceLocalOnlyCount ?? 0) > 0:
                if syncStatus?.aliceLocalOnlyCount == 1, let title = syncStatus?.aliceLocalOnlyTitles?.first {
                    "Списки сверены. Покупка «\(title)» осталась только в iCloud."
                } else {
                    "Списки сверены. Часть покупок осталась только в iCloud."
                }
            case "done": "Списки сверены"
            case "waitingForMac": "Обмен с iCloud ждёт Купасок на Mac."
            case "aliceUnavailable": "Список Алисы ещё не подключён."
            case "aliceError": "Не удалось синхронизировать список Алисы."
            case "aliceReview": "Сверка завершилась. Некоторые покупки остались в исходном списке."
            case "pending", "icloud", "ready", "running", "apply": "Обмен продолжается в фоне."
            default: "Синхронизация прервана. Попробуйте ещё раз."
            }
        }
    }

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

    func uploadList(_ list: ReminderListSnapshot, token: String) async throws -> ReminderListAcknowledgment {
        try await transport.post(prefix + "list", token: token, body: JSONEncoder().encode(list))
    }

    func synchronize(token: String) async throws -> SyncResult {
        let path = prefix + "sync"
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(64))
        var result: SyncResult = try await transport.post(path, token: token)
        while result.isRunning && clock.now < deadline {
            try await Task.sleep(for: .seconds(1))
            let body = try JSONEncoder().encode(["id": result.id])
            result = try await transport.post(path, token: token, body: body)
        }
        return result
    }

    func logout(token: String) async throws {
        let _: Logout = try await transport.post(prefix + "logout", token: token)
    }
}
