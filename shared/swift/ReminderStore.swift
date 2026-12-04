@preconcurrency import EventKit
import Foundation

@MainActor
final class ReminderStore {
    struct ListChoice: Identifiable {
        let id: String
        let source: String
    }

    enum Failure: LocalizedError {
        case listUnavailable, readFailed, titleChanged

        var errorDescription: String? {
            switch self {
            case .listUnavailable: "Список «Купить» больше недоступен. Выберите его снова."
            case .readFailed: "Не удалось прочитать список «Купить»."
            case .titleChanged: "Покупку уже изменили. Откройте её заново."
            }
        }
    }

    private let store = EKEventStore()
    private let title: String
    private let sourceType: EKSourceType?

    init(title: String = "Купить", sourceType: EKSourceType? = .calDAV) {
        self.title = title
        self.sourceType = sourceType
    }

    var authorization: EKAuthorizationStatus { EKEventStore.authorizationStatus(for: .reminder) }

    func authorize() async throws {
        if authorization == .notDetermined { _ = try await store.requestFullAccessToReminders() }
    }

    func choices() -> [ListChoice] {
        guard authorization == .fullAccess else { return [] }
        return store.calendars(for: .reminder)
            .filter { $0.title == title && $0.allowsContentModifications
                && (sourceType == nil || $0.source.sourceType == sourceType) }
            .map { ListChoice(id: $0.calendarIdentifier, source: $0.source.title) }
    }

    func changes() -> AsyncStream<Void> {
        let (stream, continuation) = AsyncStream.makeStream(of: Void.self, bufferingPolicy: .bufferingNewest(1))
        let task = Task {
            for await _ in NotificationCenter.default.notifications(named: .EKEventStoreChanged) {
                continuation.yield()
            }
            continuation.finish()
        }
        continuation.onTermination = { _ in task.cancel() }
        return stream
    }

    func read(listID: String) async throws -> [ShoppingReminder] {
        let calendar = try list(listID)
        let predicate = store.predicateForReminders(in: [calendar])
        return try await withCheckedThrowingContinuation { continuation in
            // EventKit invokes this callback on its own queue. Only value snapshots cross back.
            let snapshot: @Sendable ([EKReminder]?) -> Void = { reminders in
                guard let reminders else {
                    continuation.resume(throwing: Failure.readFailed)
                    return
                }
                let values = reminders.map { item in
                    ShoppingReminder(id: item.calendarItemIdentifier, title: item.title ?? "",
                                     notes: item.notes, completed: item.isCompleted,
                                     completionDate: item.completionDate, creationDate: item.creationDate)
                }
                continuation.resume(returning: values)
            }
            store.fetchReminders(matching: predicate, completion: snapshot)
        }
    }

    func add(_ text: String, listID: String) throws {
        let calendar = try list(listID)
        let reminder = EKReminder(eventStore: store)
        reminder.calendar = calendar
        reminder.title = text
        try store.save(reminder, commit: true)
    }

    func mark(_ item: ShoppingReminder, completed: Bool, listID: String) throws -> ShoppingReminder {
        let reminder = try reminder(item.id, listID: listID)
        reminder.isCompleted = completed
        try store.save(reminder, commit: true)
        return snapshot(reminder)
    }

    func rename(_ item: ShoppingReminder, to title: String, listID: String) throws -> ShoppingReminder {
        let reminder = try reminder(item.id, listID: listID)
        guard reminder.title == item.title else { throw Failure.titleChanged }
        reminder.title = title
        try store.save(reminder, commit: true)
        return snapshot(reminder)
    }

    private func snapshot(_ reminder: EKReminder) -> ShoppingReminder {
        ShoppingReminder(id: reminder.calendarItemIdentifier, title: reminder.title ?? "",
                                notes: reminder.notes, completed: reminder.isCompleted,
                                completionDate: reminder.completionDate, creationDate: reminder.creationDate)
    }

    func remove(_ item: ShoppingReminder, listID: String) throws {
        try store.remove(reminder(item.id, listID: listID), commit: true)
    }

    private func reminder(_ id: String, listID: String) throws -> EKReminder {
        let calendar = try list(listID)
        guard let reminder = store.calendarItem(withIdentifier: id) as? EKReminder,
              reminder.calendar.calendarIdentifier == calendar.calendarIdentifier else {
            throw Failure.listUnavailable
        }
        return reminder
    }

    private func list(_ id: String) throws -> EKCalendar {
        guard choices().contains(where: { $0.id == id }),
              let calendar = store.calendar(withIdentifier: id) else {
            throw Failure.listUnavailable
        }
        return calendar
    }
}
