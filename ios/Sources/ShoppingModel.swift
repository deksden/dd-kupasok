import EventKit
import Foundation
import Observation

@MainActor
@Observable
final class ShoppingModel {
    private struct Mark: Codable {
        let sequence: Double
        let completion: Date?
    }

    private struct Cache: Codable {
        let catalog: MobileAPI.Catalog
        let labels: [MobileAPI.Label]
    }

    private(set) var reminders: [ShoppingReminder] = []
    private(set) var choices: [ReminderStore.ListChoice] = []
    private(set) var authorization: EKAuthorizationStatus = .notDetermined
    private(set) var listID: String?
    private(set) var catalog: MobileAPI.Catalog?
    private(set) var labels: [String: MobileAPI.Label] = [:]
    private(set) var connected = false
    private(set) var connecting = false
    private(set) var serverProblem: String?
    private var marks: [String: Mark] = [:]
    var error: String?
    var showBought: Bool {
        didSet {
            defaults.set(showBought, forKey: "showBought")
            if showBought { updateLabels() }
        }
    }

    private let store: ReminderStore
    private let api: MobileAPI
    private let credential: DeviceCredential
    private let defaults: UserDefaults
    private var token: String?
    private var labelTask: Task<Void, Never>?
    private var readVersion = 0

    init(store: ReminderStore, api: MobileAPI, credential: DeviceCredential, defaults: UserDefaults) {
        self.store = store
        self.api = api
        self.credential = credential
        self.defaults = defaults
        showBought = defaults.bool(forKey: "showBought")
        listID = defaults.string(forKey: "listID")
        token = credential.read()
        connected = token != nil
        if connected, let data = defaults.data(forKey: "labels"),
           let cache = try? JSONDecoder().decode(Cache.self, from: data) {
            catalog = cache.catalog
            labels = Dictionary(cache.labels.map { ($0.raw, $0) }, uniquingKeysWith: { _, last in last })
        }
        if let data = defaults.data(forKey: "marks"),
           let saved = try? JSONDecoder().decode([String: Mark].self, from: data) {
            marks = saved
        }
    }

    var active: [ShoppingReminder] {
        reminders.filter { !$0.completed }.sorted {
            ($0.creationDate ?? .distantPast, $0.id) < ($1.creationDate ?? .distantPast, $1.id)
        }
    }

    var bought: [ShoppingReminder] {
        reminders.filter(\.completed).sorted {
            let left = marks[$0.id]?.sequence ?? 0
            let right = marks[$1.id]?.sequence ?? 0
            return ($0.completionDate ?? .distantPast, left, $0.id)
                < ($1.completionDate ?? .distantPast, right, $1.id)
        }
    }

    func watch() async {
        for await _ in store.changes() { await reload() }
    }

    func requestAccess() async {
        do {
            try await store.authorize()
            await reload()
        } catch {
            self.error = error.localizedDescription
        }
    }

    func reload() async {
        readVersion += 1
        let current = readVersion
        authorization = store.authorization
        choices = store.choices()
        guard let listID, choices.contains(where: { $0.id == listID }) else {
            reminders = []
            self.listID = nil
            labelTask?.cancel()
            return
        }
        do {
            let values = try await store.read(listID: listID)
            guard current == readVersion, self.listID == listID else { return }
            reminders = values
            marks = marks.filter { id, mark in
                values.contains { $0.id == id && $0.completed && $0.completionDate == mark.completion }
            }
            saveMarks()
            updateLabels()
        } catch {
            if current == readVersion { self.error = error.localizedDescription }
        }
    }

    func select(_ id: String) async {
        guard choices.contains(where: { $0.id == id }) else { return }
        if defaults.string(forKey: "listID") != id {
            reminders = []
            labels = [:]
            marks = [:]
            saveMarks()
            defaults.removeObject(forKey: "labels")
        }
        listID = id
        defaults.set(id, forKey: "listID")
        await reload()
    }

    func add(_ title: String) async -> Bool {
        guard let listID else { return false }
        let text = title.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, text.unicodeScalars.count <= 180 else { return false }
        do {
            try store.add(text, listID: listID)
            await reload()
            return true
        } catch {
            self.error = error.localizedDescription
            return false
        }
    }

    func toggle(_ item: ShoppingReminder) async {
        guard let listID, let current = reminders.first(where: { $0.id == item.id }),
              current.completed == item.completed else { return }
        let completed = !current.completed
        do {
            let updated = try store.mark(current, completed: completed, listID: listID)
            if let index = reminders.firstIndex(where: { $0.id == item.id }) { reminders[index] = updated }
            marks[item.id] = completed ? Mark(sequence: Date().timeIntervalSinceReferenceDate,
                                              completion: updated.completionDate) : nil
            saveMarks()
            await reload()
        } catch {
            self.error = error.localizedDescription
        }
    }

    func remove(_ item: ShoppingReminder) async {
        guard let listID, reminders.contains(where: { $0.id == item.id }) else { return }
        do {
            try store.remove(item, listID: listID)
            reminders.removeAll { $0.id == item.id }
            marks.removeValue(forKey: item.id)
            saveMarks()
            await reload()
        } catch {
            self.error = error.localizedDescription
        }
    }

    func connect(code: String) async {
        guard !connecting else { return }
        connecting = true
        defer { connecting = false }
        do {
            let replacement = try await api.pair(code: code)
            do {
                try credential.set(replacement)
            } catch {
                try? await api.logout(token: replacement)
                throw error
            }
            clearLabels()
            token = replacement
            connected = true
            serverProblem = nil
            updateLabels()
        } catch let failure as KupasokAPI.Failure {
            if case .rejected(401) = failure {
                serverProblem = "Код неверный, уже использован или истёк."
            } else if case .rejected(429) = failure {
                serverProblem = "Слишком много попыток. Попробуйте через минуту."
            } else {
                serverProblem = "Сервер сейчас недоступен."
            }
        } catch {
            serverProblem = error is URLError ? "Нет связи с сервером." : "Не удалось сохранить подключение."
        }
    }

    func disconnect() async {
        guard let oldToken = token, !connecting else { return }
        do {
            try credential.clear()
            forgetConnection()
            try await api.logout(token: oldToken)
        } catch {
            serverProblem = connected ? "Не удалось удалить подключение." :
                "Подключение удалено с iPhone. Сервер недоступен."
        }
    }

    private func forgetConnection() {
        labelTask?.cancel()
        token = nil
        connected = false
        clearLabels()
    }

    private func clearLabels() {
        catalog = nil
        labels = [:]
        defaults.removeObject(forKey: "labels")
    }

    private func saveMarks() {
        defaults.set(try? JSONEncoder().encode(marks), forKey: "marks")
    }

    private func updateLabels() {
        labelTask?.cancel()
        guard let token else { return }
        let wanted = (active + (showBought ? bought : [])).map(\.title)
        let titles = Array(Set(wanted.filter { !$0.isEmpty && $0.unicodeScalars.count <= 180 })).sorted()
        labelTask = Task {
            do {
                let latest = try await api.catalog(token: token)
                guard !Task.isCancelled, self.token == token else { return }
                if catalog?.revision != latest.revision { labels = [:] }
                catalog = latest
                serverProblem = nil
                let unknown = titles.filter { labels[$0] == nil || labels[$0]?.pending == true }
                for offset in stride(from: 0, to: unknown.count, by: 24) {
                    try Task.checkCancellation()
                    let batch = Array(unknown[offset..<min(offset + 24, unknown.count)])
                    try await refreshLabels(batch, token: token, revision: latest.revision)
                }
                saveLabels()
                for _ in 0..<3 {
                    let pending = titles.filter { labels[$0]?.pending == true }
                    guard !pending.isEmpty else { return }
                    try await Task.sleep(for: .seconds(2))
                    for offset in stride(from: 0, to: pending.count, by: 24) {
                        let batch = Array(pending[offset..<min(offset + 24, pending.count)])
                        try await refreshLabels(batch, token: token, revision: latest.revision)
                    }
                    saveLabels()
                }
            } catch is CancellationError {
            } catch {
                guard !Task.isCancelled, self.token == token else { return }
                if let failure = error as? KupasokAPI.Failure, case .rejected(401) = failure {
                    try? credential.clear()
                    forgetConnection()
                    serverProblem = "Подключите iPhone заново."
                } else {
                    serverProblem = "Сервер групп недоступен."
                }
            }
        }
    }

    private func refreshLabels(_ batch: [String], token: String, revision: String) async throws {
        let response = try await api.classify(titles: batch, token: token)
        guard !Task.isCancelled, self.token == token, response.revision == revision else { return }
        for label in response.items where batch.contains(label.raw) {
            labels[label.raw] = label
        }
    }

    private func saveLabels() {
        guard let catalog else { return }
        let visible = Set(reminders.map(\.title))
        let cached = labels.values.filter { visible.contains($0.raw) && $0.pending != true }
        defaults.set(try? JSONEncoder().encode(Cache(catalog: catalog, labels: cached)), forKey: "labels")
    }
}
