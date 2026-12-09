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
        let renamed = try store.rename(marked, to: "Рис 2 уп: круглозёрный", listID: listID)
        XCTAssertEqual(renamed.id, marked.id)
        XCTAssertEqual(renamed.title, "Рис 2 уп: круглозёрный")
        XCTAssertTrue(renamed.completed)
        XCTAssertEqual(renamed.completionDate, marked.completionDate)
        XCTAssertEqual(renamed.creationDate, marked.creationDate)
        XCTAssertThrowsError(try store.rename(marked, to: "Устаревшая правка", listID: listID))
        let unmarked = try store.mark(renamed, completed: false, listID: listID)
        XCTAssertFalse(unmarked.completed)
        XCTAssertNil(unmarked.completionDate)
        try store.remove(unmarked, listID: listID)
        let afterRemove = try await store.read(listID: listID)
        XCTAssertEqual(afterRemove.map(\.id), reminders.filter { $0.id != selected.id }.map(\.id))
        XCTAssertEqual(afterRemove.first?.title, "Рис 1 уп")

        try store.add("Гречка", listID: listID)
        try store.add("Макароны", listID: listID)
        let suite = "dev.deksden.kupasok.tests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let api = MobileAPI(transport: KupasokAPI(server: URL(string: "https://localhost")!))
        let model = ShoppingModel(store: store, api: api, credential: DeviceCredential(service: suite), defaults: defaults)
        await model.reload()
        await model.select(listID)
        let originals = model.visiblePurchases
        XCTAssertEqual(originals.count, 3)
        let first = try XCTUnwrap(originals.first)
        let second = try XCTUnwrap(originals.dropFirst().first)
        let other = try XCTUnwrap(originals.dropFirst(2).first)
        await model.toggle(first)
        await model.toggle(second)
        XCTAssertEqual(model.visiblePurchases.map(\.id), [other.id])
        model.showBought = true
        XCTAssertEqual(model.visiblePurchases.map(\.id), [other.id, second.id, first.id])
        let purchased = try XCTUnwrap(model.bought.first)
        let saved = await model.rename(purchased, to: "Чай: зелёный")
        XCTAssertTrue(saved)
        XCTAssertEqual(model.bought.first?.id, purchased.id)
        XCTAssertEqual(model.bought.first?.title, "Чай: зелёный")
        let persisted = ShoppingModel(store: store, api: api, credential: DeviceCredential(service: suite), defaults: defaults)
        await persisted.reload()
        XCTAssertEqual(persisted.visiblePurchases.map(\.id), model.visiblePurchases.map(\.id))

        let recorded = try XCTUnwrap(purchased.listEntry())
        let removedRenamed = try await store.clearRecorded([recorded], listID: listID)
        XCTAssertFalse(removedRenamed)
        let confirmed = try XCTUnwrap(model.bought.first?.listEntry())
        let removedConfirmed = try await store.clearRecorded([confirmed], listID: listID)
        XCTAssertTrue(removedConfirmed)
        let afterCleanup = try await store.read(listID: listID)
        XCTAssertEqual(afterCleanup.count, 2)
        XCTAssertEqual(afterCleanup.filter(\.completed).count, 1)

        let directory = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
        let queueURL = directory.appending(path: "list-sync.json")
        let offlineAPI = MobileAPI(transport: KupasokAPI(server: URL(string: "https://127.0.0.1:1")!))
        defer { try? FileManager.default.removeItem(at: directory) }
        let offline = ShoppingModel(store: store, api: offlineAPI, defaults: defaults, bridgeToken: "test-device",
                                    listQueueURL: queueURL)
        await offline.reload()
        let open = try XCTUnwrap(offline.active.first)
        await offline.toggle(open)
        let pending = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: queueURL)) as? [String: Any])
        let firstSnapshot = try XCTUnwrap(pending["snapshot"] as? [String: Any])
        let firstActions = try XCTUnwrap(firstSnapshot["actions"] as? [[String: Any]])
        XCTAssertNotNil(firstActions.first?["purchasedAt"])

        let restarted = ShoppingModel(store: store, api: offlineAPI, defaults: defaults, bridgeToken: "test-device",
                                      listQueueURL: queueURL)
        await restarted.reload()
        let nowBought = try XCTUnwrap(restarted.bought.first { $0.id == open.id })
        await restarted.toggle(nowBought)
        let latest = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: queueURL)) as? [String: Any])
        let latestSnapshot = try XCTUnwrap(latest["snapshot"] as? [String: Any])
        let actions = try XCTUnwrap(latestSnapshot["actions"] as? [[String: Any]])
        XCTAssertEqual(actions.count, 1)
        XCTAssertNil(actions.first?["purchasedAt"])
#else
        throw XCTSkip("Uses a disposable local calendar on an iOS simulator.")
#endif
    }
}
