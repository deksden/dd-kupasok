import EventKit
import XCTest
@testable import Kupasok

final class ReminderStoreTests: XCTestCase {
    @MainActor
    func testReadsAndUpdatesRemindersFromEventKit() async throws {
#if targetEnvironment(simulator)
        let events = EKEventStore()
        let granted = try await events.requestFullAccessToReminders()
        XCTAssertTrue(granted)
        let calendar = EKCalendar(for: .reminder, eventStore: events)
        calendar.title = "Купасок тест " + UUID().uuidString
        calendar.source = try XCTUnwrap(events.sources.first { $0.sourceType == .local })
        try events.saveCalendar(calendar, commit: true)
        defer { try? events.removeCalendar(calendar, commit: true) }

        let store = ReminderStore(title: calendar.title, sourceType: .local)
        let listID = try XCTUnwrap(store.choices().first?.id)
        try store.add("Рис 1 уп", listID: listID)
        try store.add("Рис 1 уп", listID: listID)
        let reminders = try await store.read(listID: listID)
        XCTAssertEqual(reminders.map(\.title), ["Рис 1 уп", "Рис 1 уп"])
        XCTAssertEqual(Set(reminders.map(\.id)).count, 2)
        let selected = try XCTUnwrap(reminders.first)
        let marked = try store.mark(selected, completed: true, listID: listID)
        XCTAssertTrue(marked.completed)
        XCTAssertNotNil(marked.completionDate)
        let afterMark = try await store.read(listID: listID)
        XCTAssertEqual(afterMark.filter(\.completed).map(\.id), [selected.id])
        let unmarked = try store.mark(marked, completed: false, listID: listID)
        XCTAssertFalse(unmarked.completed)
        XCTAssertNil(unmarked.completionDate)
        try store.remove(unmarked, listID: listID)
        let afterRemove = try await store.read(listID: listID)
        XCTAssertEqual(afterRemove.map(\.id), reminders.filter { $0.id != selected.id }.map(\.id))
        XCTAssertEqual(afterRemove.first?.title, "Рис 1 уп")
#else
        throw XCTSkip("Uses a disposable local calendar on an iOS simulator.")
#endif
    }
}
