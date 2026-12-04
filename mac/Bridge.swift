import EventKit
import Foundation

let listTitle = "Купить"
private let markerPrefix = "Kupasok command: "

enum BridgeError: String, Error {
    case invalidConfiguration, permission, listMissing, readFailed, serverRejected, invalidCommand
}

struct Configuration: Decodable {
    static let directory = URL.applicationSupportDirectory.appending(path: "Kupasok", directoryHint: .isDirectory)
    static let path = directory.appending(path: "config.json")

    let server: URL
    let token: String
    let listID: String

    static func load(from path: URL) throws -> Configuration {
        do {
            return try JSONDecoder().decode(Configuration.self, from: Data(contentsOf: path))
        } catch {
            throw BridgeError.invalidConfiguration
        }
    }
}

struct ShoppingItem: Identifiable, Equatable {
    let id: String
    let title: String
}

private struct Command: Decodable {
    let id: String
    let title: String
}

private struct Pull: Decodable {
    let commands: [Command]
}

private struct Snapshot: Encodable {
    let items: [String]
    let applied: [String]
}

private struct Acknowledgment: Decodable {
    let ok: Bool
}

private struct Receipt: Codable {
    let localID: String
    let externalID: String?

    init(_ reminder: EKReminder) {
        localID = reminder.calendarItemIdentifier
        externalID = reminder.calendarItemExternalIdentifier.flatMap { $0.isEmpty ? nil : $0 }
    }

    func matches(_ reminder: EKReminder) -> Bool {
        reminder.calendarItemIdentifier == localID ||
            (externalID != nil && externalID == reminder.calendarItemExternalIdentifier)
    }
}

@MainActor
final class Bridge {
    private let store = EKEventStore()
    private let config: Configuration
    private let session: URLSession
    private let receiptsURL: URL

    init(configURL: URL) throws {
        let config = try Configuration.load(from: configURL)
        guard config.server.scheme == "https", config.server.user == nil,
              config.server.password == nil, config.server.host != nil,
              config.token.count >= 32 else {
            throw BridgeError.invalidConfiguration
        }
        self.config = config
        receiptsURL = configURL.deletingLastPathComponent().appending(path: "receipts.json")
        let urlConfiguration = URLSessionConfiguration.ephemeral
        urlConfiguration.timeoutIntervalForRequest = 6
        urlConfiguration.timeoutIntervalForResource = 8
        urlConfiguration.urlCache = nil
        self.session = URLSession(configuration: urlConfiguration, delegate: RedirectGuard(), delegateQueue: nil)
    }

    func authorize() async throws {
        if EKEventStore.authorizationStatus(for: .reminder) != .fullAccess {
            guard try await store.requestFullAccessToReminders() else { throw BridgeError.permission }
        }
    }

    static func selectList() async throws -> String {
        let store = EKEventStore()
        guard try await store.requestFullAccessToReminders() else { throw BridgeError.permission }
        let matches = store.calendars(for: .reminder).filter {
            $0.title == listTitle && $0.allowsContentModifications
        }
        guard matches.count == 1, let list = matches.first else { throw BridgeError.listMissing }
        return list.calendarIdentifier
    }

    private func target() throws -> EKCalendar {
        guard let list = store.calendar(withIdentifier: config.listID),
              list.title == listTitle, list.allowsContentModifications,
              list.allowedEntityTypes.contains(.reminder) else {
            throw BridgeError.listMissing
        }
        return list
    }

    private func reminders(in list: EKCalendar) async throws -> [EKReminder] {
        let predicate = store.predicateForReminders(in: [list])
        return try await withCheckedThrowingContinuation { continuation in
            store.fetchReminders(matching: predicate) { reminders in
                if let reminders {
                    continuation.resume(returning: reminders)
                } else {
                    continuation.resume(throwing: BridgeError.readFailed)
                }
            }
        }
    }

    private func post<Response: Decodable>(_ endpoint: String, body: Data) async throws -> Response {
        let url = config.server.appendingPathComponent("kupasok").appendingPathComponent("sync").appendingPathComponent(endpoint)
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("Bearer " + config.token, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = body
        let (data, response) = try await session.data(for: request)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else {
            throw BridgeError.serverRejected
        }
        return try JSONDecoder().decode(Response.self, from: data)
    }

    private func openItems(_ reminders: [EKReminder]) -> [ShoppingItem] {
        reminders.filter { !$0.isCompleted }
            .sorted { ($0.creationDate ?? .distantPast, $0.calendarItemIdentifier) <
                      ($1.creationDate ?? .distantPast, $1.calendarItemIdentifier) }
            .compactMap { reminder in
                guard let title = reminder.title, !title.isEmpty else { return nil }
                return ShoppingItem(id: reminder.calendarItemIdentifier, title: title)
            }
    }

    private func readReceipts() throws -> [UUID: Receipt] {
        do {
            return try JSONDecoder().decode([UUID: Receipt].self, from: Data(contentsOf: receiptsURL))
        } catch let error as CocoaError where error.code == .fileReadNoSuchFile {
            return [:]
        }
    }

    private func saveReceipts(_ receipts: [UUID: Receipt]) throws {
        try JSONEncoder().encode(receipts).write(to: receiptsURL, options: .atomic)
    }

    private func migrateLegacyNotes(in reminders: [EKReminder], receipts: inout [UUID: Receipt]) throws {
        var updates: [(EKReminder, String)] = []
        for reminder in reminders {
            guard let notes = reminder.notes else { continue }
            let lines = notes.components(separatedBy: "\n")
            let retained = lines.filter { line in
                guard line.hasPrefix(markerPrefix),
                      let id = UUID(uuidString: String(line.dropFirst(markerPrefix.count))
                          .trimmingCharacters(in: .newlines)) else { return true }
                receipts[id] = Receipt(reminder)
                return false
            }
            if retained.count != lines.count { updates.append((reminder, retained.joined(separator: "\n"))) }
        }
        guard !updates.isEmpty else { return }
        try saveReceipts(receipts)
        for (reminder, notes) in updates {
            reminder.notes = notes.isEmpty ? nil : notes
            try store.save(reminder, commit: false)
        }
        try store.commit()
    }

    @discardableResult
    func synchronize(showLocalItems: ([ShoppingItem]) -> Void = { _ in }) async throws -> Int {
        guard EKEventStore.authorizationStatus(for: .reminder) == .fullAccess else {
            throw BridgeError.permission
        }
        store.reset()
        let list = try target()
        let previous = try await reminders(in: list)
        let previousItems = openItems(previous)
        showLocalItems(previousItems)
        var receipts = try readReceipts()
        try migrateLegacyNotes(in: previous, receipts: &receipts)
        let pull: Pull = try await post("pull", body: Data("{}".utf8))
        var applied: [String] = []
        var staged = false

        for command in pull.commands {
            guard let id = UUID(uuidString: command.id),
                  !command.title.isEmpty, command.title.count <= 180 else {
                throw BridgeError.invalidCommand
            }
            let exists = receipts[id].map { receipt in previous.contains(where: receipt.matches) } ?? false
            if !exists {
                let reminder = EKReminder(eventStore: store)
                reminder.calendar = list
                reminder.title = command.title
                try store.save(reminder, commit: false)
                guard !reminder.calendarItemIdentifier.isEmpty else { throw BridgeError.readFailed }
                receipts[id] = Receipt(reminder)
                staged = true
            }
            applied.append(command.id)
        }
        if staged {
            // Keep the EventKit identifiers before committing, so a retry can find items if the app stops before the server reply.
            try saveReceipts(receipts)
            try store.commit()
        }

        let current = pull.commands.isEmpty ? previous : try await reminders(in: list)
        for key in applied {
            guard let id = UUID(uuidString: key), let receipt = receipts[id],
                  current.contains(where: receipt.matches) else { throw BridgeError.readFailed }
        }
        let items = pull.commands.isEmpty ? previousItems : openItems(current)
        showLocalItems(items)
        let titles = items.map { String(String.UnicodeScalarView($0.title.unicodeScalars.prefix(180))) }
        let body = try JSONEncoder().encode(Snapshot(items: titles, applied: applied))
        let ack: Acknowledgment = try await post("push", body: body)
        guard ack.ok else { throw BridgeError.serverRejected }
        if !applied.isEmpty {
            for key in applied {
                if let id = UUID(uuidString: key) { receipts.removeValue(forKey: id) }
            }
            try saveReceipts(receipts)
        }
        return applied.count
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
