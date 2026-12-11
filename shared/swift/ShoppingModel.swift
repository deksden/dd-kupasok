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

    private struct QueuedList: Codable {
        let listID: String
        let snapshot: ReminderListSnapshot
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
    private(set) var listSyncProblem: String?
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
    private let listQueueURL: URL?
    private var token: String?
    private var labelTask: Task<Void, Never>?
    private var readVersion = 0
    private var lastReadListID: String?
    private var queuedList: QueuedList?
    private var lastCapture: QueuedList?
    private var listSendTask: Task<Void, Never>?

    init(store: ReminderStore, api: MobileAPI, credential: DeviceCredential? = nil, defaults: UserDefaults,
         fixedListID: String? = nil, bridgeToken: String? = nil, listQueueURL: URL? = nil) {
        self.store = store
        self.api = api
        self.credential = credential
        self.defaults = defaults
        self.fixedListID = fixedListID
        self.listQueueURL = listQueueURL
        showBought = defaults.bool(forKey: "showBought")
        listID = fixedListID ?? defaults.string(forKey: "listID")
        token = bridgeToken ?? credential?.read()
        connected = token != nil
        if let listQueueURL, let data = try? Data(contentsOf: listQueueURL) {
            queuedList = try? JSONDecoder().decode(QueuedList.self, from: data)
            lastCapture = queuedList
        }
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

    var agentsWebsite: URL { api.transport.server.appending(path: "kupasok/agents") }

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
            if online == false, connected {
                sendQueuedList()
                updateLabels()
            }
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

    func reload(forceListUpload: Bool = false) async {
        readVersion += 1
        let current = readVersion
        authorization = store.authorization
        choices = store.choices()
        guard let listID = fixedListID ?? listID, choices.contains(where: { $0.id == listID }) else {
            reminders = []
            self.listID = nil
            lastReadListID = nil
            labelTask?.cancel()
            return
        }
        self.listID = listID
        do {
            let values = try await store.read(listID: listID)
            guard current == readVersion, self.listID == listID else { return }
            reminders = values
            lastReadListID = listID
            queueList(force: forceListUpload)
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
        await reload()
        guard let token else {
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

    func watchListUploads() async {
        guard listQueueURL != nil else { return }
        while !Task.isCancelled {
            queueList()
            try? await Task.sleep(for: .seconds(30))
        }
    }

    private func queueList(action: ShoppingReminder? = nil, removed: Bool = false, force: Bool = false) {
        guard let listQueueURL, let listID, listID == lastReadListID, token != nil else { return }
        let now = ReminderListSnapshot.timestamp()
        let items = ReminderListSnapshot.entries(reminders)
        if !force, action == nil, let lastCapture, lastCapture.listID == listID,
           lastCapture.snapshot.items == items, now - lastCapture.snapshot.capturedAt < 20_000 {
            sendQueuedList()
            return
        }
        let captured = max(now, (lastCapture?.snapshot.capturedAt ?? 0) + 1)
        var actions = queuedList?.listID == listID ? queuedList?.snapshot.actions ?? [] : []
        if var entry = action?.listEntry() {
            let localID = entry.localID
            if let identity = (removed ? lastCapture?.snapshot.items : items)?.first(where: { $0.localID == localID }) {
                entry.id = identity.id
            }
            entry.updatedAt = max(entry.updatedAt + 1, captured)
            entry.removed = removed
            actions.removeAll { $0.localID == entry.localID }
            actions.append(entry)
        }
        let next = QueuedList(listID: listID, snapshot: ReminderListSnapshot(capturedAt: captured, items: items,
                                                                          actions: actions))
        queuedList = next
        lastCapture = next
        do {
            try FileManager.default.createDirectory(at: listQueueURL.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            try JSONEncoder().encode(next).write(to: listQueueURL, options: .atomic)
        } catch {
            listSyncProblem = "Не удалось сохранить список для отправки."
        }
        sendQueuedList()
    }

    private func sendQueuedList() {
        guard let listQueueURL, let token, listSendTask == nil, let listID,
              listID == lastReadListID, queuedList?.listID == listID else { return }
        listSendTask = Task {
            defer { listSendTask = nil }
            while self.token == token, let upload = queuedList, upload.listID == self.listID {
                do {
                    let reply = try await api.uploadList(upload.snapshot, token: token)
                    guard reply.ok, reply.purchasesSaved == true else {
                        listSyncProblem = "Сервер не подтвердил сохранение списка."
                        return
                    }
                    guard self.token == token, upload.listID == self.listID else { return }
                    if queuedList?.snapshot.capturedAt == upload.snapshot.capturedAt {
                        if FileManager.default.fileExists(atPath: listQueueURL.path) {
                            try FileManager.default.removeItem(at: listQueueURL)
                        }
                        queuedList = nil
                    }
                    listSyncProblem = nil
                    if let cutoff = reply.clearBefore {
                        let recorded = Set(reply.recorded ?? [])
                        let expired = upload.snapshot.items.filter { entry in
                            recorded.contains(entry.localID) && entry.purchasedAt.map { $0 < cutoff } == true
                        }
                        if try await store.clearRecorded(expired, listID: upload.listID) { await reload() }
                    }
                } catch {
                    if self.token == token {
                        listSyncProblem = queuedList == nil ? "Не удалось очистить купленные." : "Изменения ждут отправки."
                    }
                    return
                }
            }
        }
    }

    func select(_ id: String) async {
        guard fixedListID == nil, choices.contains(where: { $0.id == id }) else { return }
        if defaults.string(forKey: "listID") != id {
            reminders = []
            lastReadListID = nil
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
            let added = try store.add(text, listID: listID)
            reminders.append(added)
            queueList(action: added)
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
            queueList(action: updated)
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
            queueList(action: saved)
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
            let removed = try store.remove(item, listID: listID)
            reminders.removeAll { $0.id == item.id }
            marks.removeValue(forKey: item.id)
            placements.removeValue(forKey: item.id)
            saveMarks()
            savePlacements()
            queueList(action: removed, removed: true)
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
            queueList()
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
        listSendTask?.cancel()
        listSyncProblem = nil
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
