import CryptoKit
@preconcurrency import EventKit
import Foundation

struct ShoppingReminder: Identifiable, Equatable, Sendable {
    let id: String
    let title: String
    let notes: String?
    let completed: Bool
    let completionDate: Date?
    let creationDate: Date?
    let modifiedAt: Date?
    let externalID: String?

    init(_ reminder: EKReminder) {
        id = reminder.calendarItemIdentifier
        title = reminder.title ?? ""
        notes = reminder.notes
        completed = reminder.isCompleted
        completionDate = reminder.completionDate
        creationDate = reminder.creationDate
        modifiedAt = reminder.lastModifiedDate
        externalID = reminder.calendarItemExternalIdentifier
    }

    private func key(_ value: String) -> String {
        SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    func listEntry() -> ReminderListEntry? {
        let clean = title.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return nil }
        let local = key("local:" + id)
        let shared: String
        if let externalID, !externalID.isEmpty, let creationDate {
            shared = key("icloud:\(externalID):\(creationDate.timeIntervalSince1970)")
        } else {
            shared = local
        }
        let created = creationDate.map(ReminderListSnapshot.timestamp) ?? 0
        let modified = modifiedAt.map(ReminderListSnapshot.timestamp) ?? created
        let purchased = completed ? completionDate.map { Int64($0.timeIntervalSince1970) }.flatMap { $0 > 0 ? $0 : nil } : nil
        guard !completed || purchased != nil else { return nil }
        let shortened = String(String.UnicodeScalarView(clean.unicodeScalars.prefix(180)))
        return ReminderListEntry(id: shared, localID: local, title: shortened, createdAt: created,
                                 updatedAt: max(modified, (purchased ?? 0) * 1000), purchasedAt: purchased)
    }
}

struct ReminderListEntry: Codable, Equatable, Sendable {
    var id: String
    let localID: String
    let title: String
    let createdAt: Int64
    var updatedAt: Int64
    let purchasedAt: Int64?
    var removed = false
}

struct ReminderListSnapshot: Codable, Sendable {
    let capturedAt: Int64
    let items: [ReminderListEntry]
    let actions: [ReminderListEntry]

    static func timestamp(_ date: Date = Date()) -> Int64 {
        max(0, Int64(date.timeIntervalSince1970 * 1000))
    }

    static func entries(_ reminders: [ShoppingReminder]) -> [ReminderListEntry] {
        let entries = reminders.compactMap { $0.listEntry() }
        let groups = Dictionary(grouping: entries, by: \.id)
        return entries.map { entry in
            guard groups[entry.id]?.count != 1 else { return entry }
            var distinct = entry
            distinct.id = entry.localID
            return distinct
        }.sorted { ($0.createdAt, $0.id) < ($1.createdAt, $1.id) }
    }
}

struct ReminderListAcknowledgment: Decodable, Sendable {
    let ok: Bool
    let purchasesSaved: Bool?
    let clearBefore: Int64?
    let recorded: [String]?
    let syncStatus: ListSyncStatus?
}
