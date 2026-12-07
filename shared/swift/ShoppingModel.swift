import EventKit
import Foundation
import Network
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
    private var labels: [String: MobileAPI.Label] = [:]
    private(set) var connected = false
    private(set) var connecting = false
    private(set) var serverProblem: String?
    private(set) var isSynchronizing = false
    private(set) var syncMessage: String?
    private var marks: [String: Mark] = [:]
    private var placements: [String: ShoppingPlacement] = [:]
    var error: String?
    var showBought: Bool {
        didSet {
            defaults.set(showBought, forKey: "showBought")
            updateLabels()
        }
    }

    private let store: ReminderStore
    private let api: MobileAPI
    private let credential: DeviceCredential?
    private let defaults: UserDefaults
    private let fixedListID: String?
    private var token: String?
    private var labelTask: Task<Void, Never>?
    private var readVersion = 0

    init(store: ReminderStore, api: MobileAPI, credential: DeviceCredential? = nil, defaults: UserDefaults,
         fixedListID: String? = nil, bridgeToken: String? = nil) {
        self.store = store
        self.api = api
        self.credential = credential
        self.defaults = defaults
        self.fixedListID = fixedListID
        showBought = defaults.bool(forKey: "showBought")
        listID = fixedListID ?? defaults.string(forKey: "listID")
        token = bridgeToken ?? credential?.read()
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
        if let data = defaults.data(forKey: "placements"),
           let saved = try? JSONDecoder().decode([String: ShoppingPlacement].self, from: data) {
            placements = saved
        }
    }

    var active: [ShoppingReminder] {
        reminders.filter { !$0.completed }.sorted {
            (addedDate($0), $0.id) < (addedDate($1), $1.id)
        }
    }

    var bought: [ShoppingReminder] {
        reminders.filter(\.completed).sorted {
            let left = marks[$0.id]?.sequence ?? 0
            let right = marks[$1.id]?.sequence ?? 0
            return ($0.completionDate ?? .distantPast, left, $0.id)
                > ($1.completionDate ?? .distantPast, right, $1.id)
        }
    }

    var visiblePurchases: [ShoppingReminder] { active + (showBought ? bought : []) }

    var sections: [ShoppingSection] {
        let groups = catalog?.groups ?? [ShoppingSection.unclassified]
        let known = Set(groups.map(\.id))
        let grouped = Dictionary(grouping: visiblePurchases) { item in
            let id = groupID(for: item)
            return known.contains(id) ? id : ShoppingSection.unclassified.id
        }
        return groups.compactMap { group in
            grouped[group.id].map { ShoppingSection(group: group, items: $0) }
        }
    }

    func groupID(for item: ShoppingReminder) -> String {
        let placement = placement(for: item)
        if let placement, placement.awaitingLabel { return placement.groupID }
        return labels[item.title]?.groupID ?? placement?.groupID ?? ShoppingPlacement.unknownGroupID
    }

    func displayLabel(for item: ShoppingReminder) -> MobileAPI.Label? {
        placement(for: item)?.awaitingLabel == true ? nil : labels[item.title]
    }

    private func placement(for item: ShoppingReminder) -> ShoppingPlacement? {
        guard let placement = placements[item.id], placement.raw == item.title else { return nil }
        return placement
    }

    private func addedDate(_ item: ShoppingReminder) -> Date {
        placement(for: item)?.joinedGroupAt ?? item.creationDate ?? .distantPast
    }

    func watch() async {
        for await _ in store.changes() { await reload() }
    }

    func watchConnectivity() async {
        let monitor = NWPathMonitor()
        let (updates, continuation) = AsyncStream.makeStream(of: Bool.self, bufferingPolicy: .bufferingNewest(1))
        monitor.pathUpdateHandler = { @Sendable path in continuation.yield(path.status == .satisfied) }
        monitor.start(queue: DispatchQueue(label: "kupasok.connectivity"))
        defer { monitor.cancel() }
        var online: Bool?
        for await connected in updates {
            if online == false, connected { updateLabels() }
            online = connected
        }
    }

    func pauseLabels() {
        labelTask?.cancel()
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
        guard let listID = fixedListID ?? listID, choices.contains(where: { $0.id == listID }) else {
            reminders = []
            self.listID = nil
            labelTask?.cancel()
            return
        }
        self.listID = listID
        do {
            let values = try await store.read(listID: listID)
            guard current == readVersion, self.listID == listID else { return }
            reminders = values
            let currentTitles = Dictionary(values.map { ($0.id, $0.title) }, uniquingKeysWith: { first, _ in first })
            let currentPlacements = placements.filter { id, placement in currentTitles[id] == placement.raw }
            if currentPlacements != placements {
                placements = currentPlacements
                savePlacements()
            }
            marks = marks.filter { id, mark in
                values.contains { $0.id == id && $0.completed && $0.completionDate == mark.completion }
            }
            saveMarks()
            updateLabels()
        } catch {
            if current == readVersion { self.error = error.localizedDescription }
        }
    }

    func synchronize() async {
        guard !isSynchronizing else { return }
        isSynchronizing = true
        syncMessage = nil
        defer { isSynchronizing = false }
        guard let token else {
            await reload()
            syncMessage = "Подключите сервер, чтобы синхронизировать список с Алисой."
            return
        }
        do {
            let result = try await api.synchronize(token: token)
            if self.token == token { syncMessage = result.message }
        } catch is CancellationError {
            return
        } catch {
            if self.token == token {
                syncMessage = error is URLError ? "Нет связи с сервером." : "Не удалось запустить синхронизацию."
            }
        }
        await reload()
    }

    func select(_ id: String) async {
        guard fixedListID == nil, choices.contains(where: { $0.id == id }) else { return }
        if defaults.string(forKey: "listID") != id {
            reminders = []
            labels = [:]
            marks = [:]
            placements = [:]
            saveMarks()
            savePlacements()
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

    func rename(_ item: ShoppingReminder, to title: String) async -> Bool {
        guard let listID, let index = reminders.firstIndex(where: { $0.id == item.id }) else { return false }
        let text = title.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, text.unicodeScalars.count <= 180 else { return false }
        if text == item.title { return true }
        let current = reminders[index]
        let group = groupID(for: current)
        let date = placement(for: current)?.joinedGroupAt
        do {
            let saved = try store.rename(item, to: text, listID: listID)
            placements.removeValue(forKey: item.id)
            placements[saved.id] = ShoppingPlacement(raw: saved.title, groupID: group,
                                                      joinedGroupAt: date, awaitingLabel: true)
            reminders[index] = saved
            savePlacements()
            await reload()
            return true
        } catch {
            self.error = error.localizedDescription
            return false
        }
    }

    func remove(_ item: ShoppingReminder) async {
        guard let listID, reminders.contains(where: { $0.id == item.id }) else { return }
        do {
            try store.remove(item, listID: listID)
            reminders.removeAll { $0.id == item.id }
            marks.removeValue(forKey: item.id)
            placements.removeValue(forKey: item.id)
            saveMarks()
            savePlacements()
            await reload()
        } catch {
            self.error = error.localizedDescription
        }
    }

    func connect(code: String) async {
        guard let credential, !connecting else { return }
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
        guard let credential, let oldToken = token, !connecting else { return }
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

    private func savePlacements() {
        defaults.set(try? JSONEncoder().encode(placements), forKey: "placements")
    }

    private func resolvePendingEdits() {
        let now = Date()
        var updated = placements
        for (id, placement) in placements where placement.awaitingLabel {
            if let label = labels[placement.raw] {
                updated[id] = placement.applying(label, at: now)
            }
        }
        if updated != placements {
            placements = updated
            savePlacements()
        }
    }

    private func updateLabels() {
        labelTask?.cancel()
        guard let token else { return }
        let edits = placements.values.filter(\.awaitingLabel).map(\.raw)
        let wanted = edits + visiblePurchases.map(\.title)
        let titles = Array(Set(wanted.filter { !$0.isEmpty && $0.unicodeScalars.count <= 180 })).sorted()
        labelTask = Task {
            do {
                let latest = try await api.catalog(token: token)
                guard !Task.isCancelled, self.token == token else { return }
                if catalog?.revision != latest.revision { labels = [:] }
                catalog = latest
                serverProblem = nil
                saveLabels()
                var retryDelay = 2
                while true {
                    resolvePendingEdits()
                    let pending = titles.filter { labels[$0] == nil || labels[$0]?.pending == true }
                    guard !pending.isEmpty else { return }
                    for offset in stride(from: 0, to: pending.count, by: 24) {
                        try Task.checkCancellation()
                        let batch = Array(pending[offset..<min(offset + 24, pending.count)])
                        try await refreshLabels(batch, token: token, revision: latest.revision)
                    }
                    try Task.checkCancellation()
                    resolvePendingEdits()
                    saveLabels()
                    guard titles.contains(where: { labels[$0] == nil || labels[$0]?.pending == true }) else { return }
                    try await Task.sleep(for: .seconds(retryDelay))
                    retryDelay = min(retryDelay * 2, 60)
                }
            } catch is CancellationError {
            } catch {
                guard !Task.isCancelled, self.token == token else { return }
                if let credential, let failure = error as? KupasokAPI.Failure, case .rejected(401) = failure {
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
