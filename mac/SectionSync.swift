import EventKit
import Foundation

@MainActor
final class SectionSync {
    enum Failure: Error {
        case catalogChanged, nativeWrite
    }

    private let api: MobileAPI
    private let token: String
    private let receiptsURL: URL
    private var revision: String?
    private var labels: [String: String] = [:]

    init(api: MobileAPI, token: String, receiptsURL: URL) {
        self.api = api
        self.token = token
        self.receiptsURL = receiptsURL
    }

    func run(listID: String, reminders: [EKReminder]) async throws {
        let purchases = reminders.compactMap { reminder -> (id: String, title: String)? in
            guard let title = reminder.title, !title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  title.unicodeScalars.count <= 180 else { return nil }
            return (reminder.calendarItemIdentifier, title)
        }
        guard !purchases.isEmpty else { return }
        let catalog = try await api.catalog(token: token)
        if revision != catalog.revision {
            labels.removeAll()
            revision = catalog.revision
        }
        let titles = Set(purchases.map(\.title))
        labels = labels.filter { titles.contains($0.key) }
        let missing = titles.subtracting(labels.keys).sorted()
        for offset in stride(from: 0, to: missing.count, by: 24) {
            let batch = Array(missing[offset..<min(offset + 24, missing.count)])
            let response = try await api.classify(titles: batch, token: token)
            guard response.revision == catalog.revision else { throw Failure.catalogChanged }
            for label in response.items where label.pending != true && titles.contains(label.raw) {
                labels[label.raw] = label.groupID
            }
        }

        let names = Dictionary(catalog.groups.map { ($0.id, $0.name) }, uniquingKeysWith: { first, _ in first })
        let placements = Dictionary(purchases.compactMap { purchase -> (String, [String])? in
            guard let group = labels[purchase.title], let name = names[group], !name.isEmpty else { return nil }
            return (purchase.id, [purchase.title, name])
        }, uniquingKeysWith: { first, _ in first })
        guard !placements.isEmpty else { return }

        let receipts = readReceipts()
        guard let updated = KupasokPlaceReminders(listID, catalog.groups.map(\.name), placements, receipts)
        else { throw Failure.nativeWrite }
        let ids = Set(purchases.map(\.id))
        let merged = receipts.filter { ids.contains($0.key) && placements[$0.key] == nil }
            .merging(updated) { _, latest in latest }
        if merged != receipts {
            try JSONEncoder().encode(merged).write(to: receiptsURL, options: .atomic)
        }
    }

    private func readReceipts() -> [String: String] {
        guard let data = try? Data(contentsOf: receiptsURL),
              let receipts = try? JSONDecoder().decode([String: String].self, from: data)
        else { return [:] }
        return receipts
    }
}
