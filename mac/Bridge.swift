import EventKit
import Foundation

let listTitle = "Купить"
private let markerPrefix = "Kupasok command: "

enum BridgeError: String, Error {
    case invalidConfiguration, permission, listMissing, readFailed, serverRejected, invalidCommand, purchaseHistoryUnavailable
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

private struct Command: Decodable {
    let id: String
    let title: String
    let skipExisting: Bool?
}

private struct Pull: Decodable {
    let commands: [Command]
    let removals: [Removal]?
}

private struct PullOptions: Encodable {
    let acceptRemovals = true
}

private struct Removal: Decodable {
    let id: String
    let reminderID: String
    let updatedAt: Int64
    let title: String
}

private struct Snapshot: Encodable {
    let items: [String]
    let applied: [String]
    let appliedRemovals: [String]
    let skippedRemovals: [String]
    let reminders: ReminderListSnapshot
    let includeSyncStatus = true
}

private struct Wake: Decodable {
    let sync: Bool
}

struct PurchaseSettings: Codable {
    let autoClear: Bool
}

private struct DuplicateScan: Encodable {
    let titles: [String]
    let protected: [Bool]
}

private struct DuplicatePlan: Decodable {
    struct Match: Decodable {
        let keep: Int
        let remove: Int
    }

    let duplicates: [Match]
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

private func purchaseKey(_ title: String) -> String {
    title.precomposedStringWithCanonicalMapping.lowercased()
        .replacingOccurrences(of: "ё", with: "е")
        .split(whereSeparator: \.isWhitespace).joined(separator: " ")
}

@MainActor
final class Bridge {
    private let store = EKEventStore()
    private let config: Configuration
    private let api: KupasokAPI
    private let duplicateAPI: KupasokAPI
    private let wakeAPI: KupasokAPI
    private let sections: SectionSync
    private let receiptsURL: URL
    private(set) var sectionsProblem: String?
    private(set) var syncStatus: ListSyncStatus?

    init(configURL: URL) throws {
        let config = try Configuration.load(from: configURL)
        guard config.server.scheme == "https", config.server.user == nil,
              config.server.password == nil, config.server.host != nil,
              config.token.count >= 32 else {
            throw BridgeError.invalidConfiguration
        }
        self.config = config
        receiptsURL = configURL.deletingLastPathComponent().appending(path: "receipts.json")
        let transport = KupasokAPI(server: config.server)
        api = transport
        duplicateAPI = KupasokAPI(server: config.server, timeout: 12)
        wakeAPI = KupasokAPI(server: config.server, timeout: 20)
        sections = SectionSync(api: MobileAPI(transport: transport), token: config.token,
                               receiptsURL: configURL.deletingLastPathComponent().appending(path: "sections.json"))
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
        do {
            return try await api.post("kupasok/sync/" + endpoint, token: config.token, body: body)
        } catch is KupasokAPI.Failure {
            throw BridgeError.serverRejected
        }
    }

    var agentAccess: AgentSettingsAPI { AgentSettingsAPI(transport: api, token: config.token) }

    func issuePairingCode() async throws -> KupasokAPI.PairingCode {
        try await api.issuePairingCode(bridgeToken: config.token)
    }

    func requestManualSync() async throws -> MobileAPI.SyncResult {
        try await MobileAPI(transport: api).synchronize(token: config.token)
    }

    func waitForSyncRequest() async throws -> Bool {
        let wake: Wake = try await wakeAPI.post("kupasok/sync/wake", token: config.token)
        return wake.sync
    }

    func classificationSettings(selection: ClassificationSettings.Selection?) async throws -> ClassificationSettings {
        let body = if let selection { try JSONEncoder().encode(selection) } else { Data("{}".utf8) }
        return try await api.post("kupasok/mobile/v1/classification/settings", token: config.token, body: body)
    }

    func shoppingRules(_ rules: ShoppingRules?) async throws -> ShoppingRules {
        let path = "kupasok/mobile/v1/shopping/rules"
        if let rules {
            return try await api.post(path, token: config.token, body: JSONEncoder().encode(rules))
        }
        return try await api.post(path, token: config.token)
    }

    func purchaseSettings(autoClear: Bool?) async throws -> PurchaseSettings {
        let body = if let autoClear { try JSONEncoder().encode(PurchaseSettings(autoClear: autoClear)) }
                   else { Data("{}".utf8) }
        return try await post("purchase-settings", body: body)
    }

    func shoppingModel(defaults: UserDefaults) -> ShoppingModel {
        ShoppingModel(store: ReminderStore(sourceType: nil), api: MobileAPI(transport: api), defaults: defaults,
                      fixedListID: config.listID, bridgeToken: config.token)
    }

    private func orderedOpenReminders(_ reminders: [EKReminder]) -> [EKReminder] {
        reminders.filter { !$0.isCompleted }
            .sorted { ($0.creationDate ?? .distantPast, $0.calendarItemIdentifier) <
                      ($1.creationDate ?? .distantPast, $1.calendarItemIdentifier) }
    }

    private func clearPurchased(_ recorded: [EKReminder], selected: Set<String>, before: Int64?) async throws -> Set<String> {
        let candidates = recorded.compactMap { reminder -> (id: String, date: Date, title: String)? in
            let id = reminder.calendarItemIdentifier
            guard let date = reminder.completionDate, let title = reminder.title,
                  selected.contains(id) || before.map({ date.timeIntervalSince1970 < Double($0) }) == true else {
                return nil
            }
            return (id, date, title)
        }
        guard !candidates.isEmpty else { return [] }
        let list = try target()
        let latest = try await reminders(in: list)
        let byID = Dictionary(latest.map { ($0.calendarItemIdentifier, $0) }, uniquingKeysWith: { first, _ in first })
        let removed = try candidates.compactMap { candidate -> String? in
            guard let fresh = byID[candidate.id], fresh.isCompleted,
                  fresh.completionDate == candidate.date, fresh.title == candidate.title else { return nil }
            try store.remove(fresh, commit: false)
            return candidate.id
        }
        if !removed.isEmpty { try store.commit() }
        return Set(removed)
    }

    private func hasReminderDetails(_ reminder: EKReminder) -> Bool {
        reminder.notes?.isEmpty == false || reminder.url != nil || reminder.location?.isEmpty == false ||
            reminder.hasAlarms || reminder.hasRecurrenceRules || reminder.priority != 0 ||
            reminder.startDateComponents != nil || reminder.dueDateComponents != nil
    }

    private func deduplicate(_ reminders: [EKReminder], in list: EKCalendar,
                             receipts: inout [UUID: Receipt]) async throws -> [EKReminder] {
        let eligible = orderedOpenReminders(reminders).filter {
            guard let title = $0.title else { return false }
            return !title.isEmpty && title.unicodeScalars.count <= 180
        }
        guard eligible.count > 1 else { return reminders }
        let ids = eligible.map(\.calendarItemIdentifier)
        let modifications = eligible.map(\.lastModifiedDate)
        let plain = KupasokPlainReminderIDs(list.calendarIdentifier, ids)
        guard !plain.isEmpty else { return reminders }
        let scan = DuplicateScan(titles: eligible.map { $0.title ?? "" }, protected: eligible.map {
            hasReminderDetails($0) || !plain.contains($0.calendarItemIdentifier)
        })
        let plan: DuplicatePlan
        do {
            plan = try await duplicateAPI.post("kupasok/sync/deduplicate", token: config.token,
                                               body: JSONEncoder().encode(scan))
        } catch {
            return reminders
        }
        let removalIndices = Set(plan.duplicates.map(\.remove))
        guard !plan.duplicates.isEmpty else { return reminders }
        guard removalIndices.count == plan.duplicates.count,
              removalIndices.isDisjoint(with: plan.duplicates.map(\.keep)),
              plan.duplicates.allSatisfy({ eligible.indices.contains($0.keep) && eligible.indices.contains($0.remove)
                  && !scan.protected[$0.remove] }) else { throw BridgeError.invalidCommand }

        store.reset()
        let currentList = try target()
        let latest = try await self.reminders(in: currentList)
        let byID = Dictionary(latest.map { ($0.calendarItemIdentifier, $0) }, uniquingKeysWith: { first, _ in first })
        let stillPlain = KupasokPlainReminderIDs(currentList.calendarIdentifier, plan.duplicates.map {
            ids[$0.remove]
        })
        var replacements: [(EKReminder, EKReminder)] = []
        for pair in plan.duplicates {
            guard let keeper = byID[ids[pair.keep]], !keeper.isCompleted,
                  keeper.title == scan.titles[pair.keep],
                  let duplicate = byID[ids[pair.remove]], !duplicate.isCompleted,
                  duplicate.title == scan.titles[pair.remove],
                  duplicate.lastModifiedDate == modifications[pair.remove],
                  !hasReminderDetails(duplicate), stillPlain.contains(duplicate.calendarItemIdentifier) else { continue }
            replacements.append((keeper, duplicate))
        }
        guard !replacements.isEmpty else { return latest }
        for key in Array(receipts.keys) {
            guard let receipt = receipts[key], let replacement = replacements.first(where: { receipt.matches($0.1) }) else {
                continue
            }
            receipts[key] = Receipt(replacement.0)
        }
        try saveReceipts(receipts)
        for (_, duplicate) in replacements {
            try store.remove(duplicate, commit: false)
        }
        try store.commit()
        let updated = try await self.reminders(in: currentList)
        guard replacements.allSatisfy({ pair in
            updated.contains { $0.calendarItemIdentifier == pair.0.calendarItemIdentifier && !$0.isCompleted }
        }) else { throw BridgeError.readFailed }
        return updated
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
    func synchronize(clearSelected: Set<String> = []) async throws -> Int {
        guard EKEventStore.authorizationStatus(for: .reminder) == .fullAccess else {
            throw BridgeError.permission
        }
        let pull: Pull = try await post("pull", body: JSONEncoder().encode(PullOptions()))
        store.reset()
        let list = try target()
        var previous = try await reminders(in: list)
        var appliedRemovals: [String] = []
        var skippedRemovals: [String] = []
        var removedAny = false
        for command in pull.removals ?? [] {
            let matches = previous.compactMap { reminder -> (EKReminder, ReminderListEntry)? in
                guard let entry = ShoppingReminder(reminder).listEntry(), entry.id == command.reminderID else { return nil }
                return (reminder, entry)
            }
            if matches.isEmpty {
                appliedRemovals.append(command.id)
            } else if matches.count == 1, let (reminder, entry) = matches.first,
                      !reminder.isCompleted, entry.updatedAt == command.updatedAt, entry.title == command.title {
                try store.remove(reminder, commit: false)
                appliedRemovals.append(command.id)
                removedAny = true
            } else {
                skippedRemovals.append(command.id)
            }
        }
        if removedAny {
            try store.commit()
            previous = try await reminders(in: list)
        }
        var receipts = try readReceipts()
        try migrateLegacyNotes(in: previous, receipts: &receipts)
        var applied: [String] = []
        var staged = false
        var reused = false
        var openByTitle = Dictionary(previous.filter { !$0.isCompleted }.map { (purchaseKey($0.title ?? ""), $0) },
                                     uniquingKeysWith: { first, _ in first })

        let commands = pull.commands.filter { $0.skipExisting != true } + pull.commands.filter { $0.skipExisting == true }
        for command in commands {
            guard let id = UUID(uuidString: command.id),
                  !command.title.isEmpty, command.title.count <= 180 else {
                throw BridgeError.invalidCommand
            }
            let exists = receipts[id].map { receipt in previous.contains(where: receipt.matches) } ?? false
            if !exists {
                let key = purchaseKey(command.title)
                if command.skipExisting == true, let reminder = openByTitle[key] {
                    receipts[id] = Receipt(reminder)
                    reused = true
                } else {
                    let reminder = EKReminder(eventStore: store)
                    reminder.calendar = list
                    reminder.title = command.title
                    try store.save(reminder, commit: false)
                    guard !reminder.calendarItemIdentifier.isEmpty else { throw BridgeError.readFailed }
                    receipts[id] = Receipt(reminder)
                    openByTitle[key] = reminder
                    staged = true
                }
            }
            applied.append(command.id)
        }
        if staged || reused {
            // Keep the EventKit identifiers before committing, so a retry can find items if the app stops before the server reply.
            try saveReceipts(receipts)
            if staged { try store.commit() }
        }

        let pendingCleanup = pull.commands.isEmpty ? previous : try await reminders(in: list)
        let current = try await deduplicate(pendingCleanup, in: list, receipts: &receipts)
        for key in applied {
            guard let id = UUID(uuidString: key), let receipt = receipts[id],
                  current.contains(where: receipt.matches) else { throw BridgeError.readFailed }
        }
        let items = orderedOpenReminders(current).compactMap { reminder in
            reminder.title.flatMap { $0.isEmpty ? nil : $0 }
        }
        let titles = items.map { String(String.UnicodeScalarView($0.unicodeScalars.prefix(180))) }
        let snapshot = ReminderListSnapshot(capturedAt: ReminderListSnapshot.timestamp(),
                                            items: ReminderListSnapshot.entries(current.map(ShoppingReminder.init)), actions: [])
        let body = try JSONEncoder().encode(Snapshot(items: titles, applied: applied, appliedRemovals: appliedRemovals,
                                                     skippedRemovals: skippedRemovals, reminders: snapshot))
        let ack: ReminderListAcknowledgment = try await post("push", body: body)
        guard ack.ok else { throw BridgeError.serverRejected }
        syncStatus = ack.syncStatus
        if !applied.isEmpty {
            for key in applied {
                if let id = UUID(uuidString: key) { receipts.removeValue(forKey: id) }
            }
            try saveReceipts(receipts)
        }
        if !clearSelected.isEmpty && ack.purchasesSaved != true { throw BridgeError.purchaseHistoryUnavailable }
        let recorded = Set(ack.recorded ?? [])
        let confirmed = current.filter { reminder in
            ShoppingReminder(reminder).listEntry().map { recorded.contains($0.localID) } == true
        }
        let removedIDs = try await clearPurchased(confirmed, selected: clearSelected, before: ack.clearBefore)
        do {
            try await sections.run(listID: config.listID, reminders: current.filter { !removedIDs.contains($0.calendarItemIdentifier) })
            sectionsProblem = nil
        } catch {
            sectionsProblem = "Не удалось обновить разделы в «Напоминаниях»."
        }
        return applied.count + appliedRemovals.count
    }
}
