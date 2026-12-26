import AppKit
import CoreServices
import SwiftUI

@MainActor
final class SyncModel: ObservableObject {
    @Published private(set) var shopping: ShoppingModel?
    @Published private(set) var lastSync: Date?
    @Published private(set) var problem: String?
    @Published private(set) var sectionsProblem: String?
    @Published private(set) var isSyncing = false
    @Published private(set) var isManualSyncing = false
    @Published private(set) var manualSyncProblem: String?
    @Published private(set) var listSyncStatus: ListSyncStatus?

    private let configURL: URL
    private var bridge: Bridge?
    private var clearAfterSync = Set<String>()

    init(configURL: URL) {
        self.configURL = configURL
    }

    func syncNow(requestAccess: Bool = false, clearSelected: Set<String> = []) {
        guard !isSyncing else {
            clearAfterSync.formUnion(clearSelected)
            return
        }
        isSyncing = true
        Task {
            defer {
                isSyncing = false
                if !clearAfterSync.isEmpty {
                    let selected = clearAfterSync
                    clearAfterSync = []
                    syncNow(clearSelected: selected)
                }
            }
            do {
                let bridge = try self.bridge ?? Bridge(configURL: configURL)
                self.bridge = bridge
                if requestAccess { try await bridge.authorize() }
                let count = try await bridge.synchronize(clearSelected: clearSelected)
                listSyncStatus = bridge.syncStatus
                if let issue = bridge.sectionsProblem, sectionsProblem != issue { report(issue) }
                sectionsProblem = bridge.sectionsProblem
                if lastSync == nil || count > 0 || problem != nil {
                    print("Купасок: синхронизация выполнена. Применено команд: \(count).")
                }
                lastSync = Date()
                problem = nil
            } catch {
                if let status = bridge?.syncStatus { listSyncStatus = status }
                let message = syncErrorMessage(error)
                if problem != message { report(message) }
                problem = message
            }
        }
    }

    func manualSync() {
        guard !isManualSyncing else { return }
        isManualSyncing = true
        manualSyncProblem = nil
        Task {
            defer { isManualSyncing = false }
            do {
                let bridge = try self.bridge ?? Bridge(configURL: configURL)
                self.bridge = bridge
                try await bridge.authorize()
                let result = try await bridge.requestManualSync()
                if let status = result.syncStatus { listSyncStatus = status }
                if result.phase != "done" && result.phase != "differences" { manualSyncProblem = result.message }
            } catch {
                manualSyncProblem = syncErrorMessage(error)
            }
        }
    }

    func listenForSyncRequests() async {
        while !Task.isCancelled {
            do {
                let bridge = try self.bridge ?? Bridge(configURL: configURL)
                self.bridge = bridge
                if try await bridge.waitForSyncRequest() {
                    syncNow()
                    try await Task.sleep(for: .seconds(2))
                }
            } catch {
                try? await Task.sleep(for: .seconds(10))
            }
        }
    }

    var syncSummary: String {
        if let lastSync { return "Последняя синхронизация \(syncDate(lastSync))" }
        return "Синхронизации ещё не было"
    }

    struct Indicator {
        let text: String
        let symbol: String
        let color: Color
        var help: String? = nil

        static func waiting(_ text: String, help: String? = nil) -> Self {
            Self(text: text, symbol: "clock", color: .secondary, help: help)
        }

        static func warning(_ text: String, help: String? = nil) -> Self {
            Self(text: text, symbol: "exclamationmark.circle.fill", color: .orange, help: help)
        }

        static func ready(_ text: String, help: String? = nil) -> Self {
            Self(text: text, symbol: "checkmark.circle.fill", color: .green, help: help)
        }
    }

    var icloudIndicator: Indicator {
        let uploaded = listSyncStatus?.icloudAt.map(Date.init(timeIntervalSince1970:)) ?? lastSync
        let details = uploaded.map { "Сервер получил снимок «Купить» \(syncDate($0))" }
        if let problem { return .warning("Ошибка обмена", help: details ?? problem) }
        if let count = listSyncStatus?.waitingForICloud, count > 0 {
            return .waiting("В очереди \(count)", help: details)
        }
        guard let uploaded else { return .waiting(isSyncing ? "Отправка…" : "Ждёт отправки") }
        if Date().timeIntervalSince(uploaded) > 90 {
            return .warning("Снимок устарел", help: details)
        }
        return .ready("Отправлено \(syncDate(uploaded))", help: details)
    }

    var aliceIndicator: Indicator {
        guard let status = listSyncStatus else { return .waiting("Ждёт данных сервера") }
        guard status.aliceEnabled else { return .waiting("Подключение не настроено") }
        let read = status.aliceReadAt.map(Date.init(timeIntervalSince1970:))
        let compared = status.aliceComparedAt.map(Date.init(timeIntervalSince1970:))
        let details = read.map { "Сервер прочитал список Алисы \(syncDate($0))" }
        if status.aliceFailedAt != nil { return .warning("Ошибка обмена", help: details) }
        guard let read else { return .waiting("Ждёт первого опроса") }
        if Date().timeIntervalSince(read) > 180 { return .warning("Давно не обновлялась", help: details) }
        if let count = status.aliceComparisonCount, count > 0 {
            return .waiting("Ждёт сравнения \(count)", help: details)
        }
        if status.waitingForAlice > 0 { return .waiting("В очереди \(status.waitingForAlice)", help: details) }
        if status.needsAliceComparison || status.waitingForICloud > 0 || compared == nil {
            return .waiting("Ждёт сверки", help: details)
        }
        guard let compared, Date().timeIntervalSince(compared) <= 180 else {
            return .warning("Сверка устарела", help: details)
        }
        if let count = status.aliceDifferenceCount, count > 0 {
            let missing = [
                ("Есть в iCloud", status.aliceMissingTitles ?? []),
                ("Есть у Алисы", status.icloudMissingTitles ?? [])
            ].compactMap { source, titles in
                titles.isEmpty ? nil : "\(source)\n\(titles.joined(separator: "\n"))"
            }
            return .warning("Списки различаются (\(count))", help: missing.joined(separator: "\n\n"))
        }
        return .ready("Сверено \(syncDate(compared))", help: details)
    }

    func agentAccess() throws -> AgentSettingsAPI {
        let bridge = try self.bridge ?? Bridge(configURL: configURL)
        self.bridge = bridge
        return bridge.agentAccess
    }

    func issuePairingCode() async throws -> KupasokAPI.PairingCode {
        let bridge = try self.bridge ?? Bridge(configURL: configURL)
        self.bridge = bridge
        return try await bridge.issuePairingCode()
    }

    func classificationSettings(selection: ClassificationSettings.Selection?) async throws -> ClassificationSettings {
        let bridge = try self.bridge ?? Bridge(configURL: configURL)
        self.bridge = bridge
        let settings = try await bridge.classificationSettings(selection: selection)
        if selection != nil {
            await shopping?.reload()
            syncNow()
        }
        return settings
    }

    func shoppingRules(_ rules: ShoppingRules? = nil) async throws -> ShoppingRules {
        let bridge = try self.bridge ?? Bridge(configURL: configURL)
        self.bridge = bridge
        let result = try await bridge.shoppingRules(rules)
        if rules != nil {
            await shopping?.reload()
            syncNow()
        }
        return result
    }

    func purchaseSettings(autoClear: Bool? = nil) async throws -> PurchaseSettings {
        let bridge = try self.bridge ?? Bridge(configURL: configURL)
        self.bridge = bridge
        let result = try await bridge.purchaseSettings(autoClear: autoClear)
        if autoClear != nil { syncNow() }
        return result
    }

    func prepareShopping() {
        guard shopping == nil else { return }
        do {
            let bridge = try self.bridge ?? Bridge(configURL: configURL)
            self.bridge = bridge
            shopping = bridge.shoppingModel(defaults: .standard)
        } catch {
            problem = syncErrorMessage(error)
        }
    }
}

private func syncErrorMessage(_ error: Error) -> String {
    switch error as? BridgeError {
    case .permission: "Разрешите Купаску доступ к «Напоминаниям» в Системных настройках."
    case .invalidConfiguration: "Проверьте файл настроек Купаска."
    case .listMissing: "Список «Купить» недоступен в «Напоминаниях»."
    case .readFailed: "Не удалось прочитать список «Купить»."
    case .invalidCommand: "Купасок получил некорректную покупку от сервера."
    case .serverRejected: "Сервер отклонил синхронизацию."
    case .purchaseHistoryUnavailable: "Не удалось подтвердить сохранение покупок в статистике."
    case nil: error is URLError ? "Нет связи с сервером." : "Синхронизация прервана. Попробуйте ещё раз."
    }
}

private func report(_ message: String) {
    FileHandle.standardError.write(Data("Купасок: \(message)\n".utf8))
}

private func syncDate(_ date: Date) -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "ru_RU")
    formatter.dateStyle = Calendar.current.isDateInToday(date) ? .none : .short
    formatter.timeStyle = .short
    return formatter.dateStyle == .none ? "в \(formatter.string(from: date))" : formatter.string(from: date)
}

@MainActor
private final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let model: SyncModel
    private let showOnLaunch: Bool
    private var statusItem: NSStatusItem?
    private var window: NSWindow?
    private var settingsWindow: NSWindow?
    private var timer: Timer?
    private var syncListener: Task<Void, Never>?
    private let status = NSMenuItem()
    private let sync = NSMenuItem(title: "Синхронизировать сейчас", action: #selector(syncNow), keyEquivalent: "r")

    init(model: SyncModel, showOnLaunch: Bool) {
        self.model = model
        self.showOnLaunch = showOnLaunch
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu(title: "Купасок")
        appMenu.addItem(menuItem("Открыть список", #selector(openList), key: "o"))
        appMenu.addItem(menuItem("Настройки…", #selector(openSettings), key: ","))
        appMenu.addItem(.separator())
        appMenu.addItem(menuItem("Выйти из Купаска", #selector(quit), key: "q"))
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Правка")
        editMenu.addItem(withTitle: "Отменить", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = editMenu.addItem(withTitle: "Повторить", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Вырезать", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Скопировать", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Вставить", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Выбрать всё", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)
        NSApp.mainMenu = mainMenu

        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        let icon = NSImage(systemSymbolName: "basket", accessibilityDescription: "Купасок")
        icon?.isTemplate = true
        item.button?.image = icon
        item.button?.toolTip = "Купасок"
        item.button?.setAccessibilityLabel("Купасок")

        let menu = NSMenu()
        menu.delegate = self
        menu.autoenablesItems = false
        status.isEnabled = false
        menu.addItem(status)
        menu.addItem(.separator())
        menu.addItem(menuItem("Открыть список", #selector(openList), key: "o"))
        sync.target = self
        menu.addItem(sync)
        menu.addItem(menuItem("Подключить iPhone…", #selector(pairPhone), key: ""))
        menu.addItem(menuItem("Настройки…", #selector(openSettings), key: ","))
        menu.addItem(.separator())
        menu.addItem(menuItem("Выйти из Купаска", #selector(quit), key: "q"))
        item.menu = menu
        statusItem = item

        NSWorkspace.shared.notificationCenter.addObserver(
            self, selector: #selector(wake), name: NSWorkspace.didWakeNotification, object: nil
        )
        timer = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.model.syncNow() }
        }
        let launchEvent = NSAppleEventManager.shared().currentAppleEvent
        let launchedAtLogin = launchEvent?.eventID == kAEOpenApplication &&
            launchEvent?.paramDescriptor(forKeyword: keyAEPropData)?.enumCodeValue == keyAELaunchedAsLogInItem
        if showOnLaunch && !launchedAtLogin { openList() }
        model.syncNow(requestAccess: true)
        syncListener = Task { await model.listenForSyncRequests() }
    }

    func applicationWillTerminate(_ notification: Notification) { syncListener?.cancel() }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        openList()
        return false
    }

    func menuWillOpen(_ menu: NSMenu) {
        status.title = model.isSyncing || model.isManualSyncing ? "Синхронизация…" :
            model.problem == nil ? model.syncSummary : "Синхронизация прервана"
        sync.isEnabled = !model.isManualSyncing
    }

    private func menuItem(_ title: String, _ action: Selector, key: String) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
        item.target = self
        return item
    }

    @objc private func openList() {
        model.prepareShopping()
        if window == nil {
            let preferredHeight: CGFloat = 680
            let minimumHeight: CGFloat = 520
            let frameName = "Kupasok List"
            let listWindow = NSWindow(
                contentRect: NSRect(x: 0, y: 0, width: 440, height: preferredHeight),
                styleMask: [.titled, .closable, .miniaturizable, .resizable],
                backing: .buffered, defer: false
            )
            listWindow.title = "Купасок"
            let content = NSHostingView(rootView: ShoppingListView(model: model, openSettings: openSettings))
            content.sizingOptions = []
            listWindow.contentView = content
            listWindow.isReleasedWhenClosed = false
            listWindow.center()
            // Registering the autosave name restores the previous frame.
            listWindow.setFrameAutosaveName(frameName)
            let sizingMigration = "kupasokListFrameAutosaveOrderFixed"
            var minimumContentHeight = minimumHeight
            if let visible = (listWindow.screen ?? NSScreen.main)?.visibleFrame {
                var frame = listWindow.frame
                let chromeHeight = frame.height - listWindow.contentRect(forFrameRect: frame).height
                minimumContentHeight = min(minimumHeight, max(1, visible.height - chromeHeight))
                let needsExpansion = frame.height < minimumContentHeight + chromeHeight ||
                    !UserDefaults.standard.bool(forKey: sizingMigration)
                let desiredHeight = needsExpansion ? max(frame.height, preferredHeight + chromeHeight) : frame.height
                let height = min(visible.height, desiredHeight)
                frame.origin.y = min(visible.maxY - height, max(visible.minY, frame.maxY - height))
                frame.size.height = height
                listWindow.setFrame(frame, display: false)
                UserDefaults.standard.set(true, forKey: sizingMigration)
            }
            listWindow.contentMinSize = NSSize(width: 360, height: minimumContentHeight)
            listWindow.saveFrame(usingName: frameName)
            window = listWindow
        }
        NSApp.activate()
        window?.deminiaturize(nil)
        window?.makeKeyAndOrderFront(nil)
    }

    @objc private func syncNow() { model.manualSync() }
    @objc private func openSettings() {
        if settingsWindow == nil {
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 480, height: 390),
                                  styleMask: [.titled, .closable], backing: .buffered, defer: false)
            window.title = "Настройки Купаска"
            window.isReleasedWhenClosed = false
            window.contentViewController = NSHostingController(rootView: ClassificationSettingsView(sync: model))
            window.center()
            settingsWindow = window
        }
        NSApp.activate()
        settingsWindow?.makeKeyAndOrderFront(nil)
    }

    @objc private func pairPhone() {
        Task {
            let alert = NSAlert()
            do {
                let pairing = try await model.issuePairingCode()
                alert.messageText = "Код подключения"
                alert.informativeText = "\(pairing.code)\n\nВведите его в Купаске на iPhone. Код действует \(pairing.expiresIn / 60) минут и используется один раз."
                alert.addButton(withTitle: "Скопировать код")
                alert.addButton(withTitle: "Закрыть")
                NSApp.activate()
                if alert.runModal() == .alertFirstButtonReturn {
                    let pasteboard = NSPasteboard.general
                    pasteboard.clearContents()
                    pasteboard.setString(pairing.code, forType: .string)
                }
            } catch {
                alert.messageText = "Не удалось получить код"
                alert.informativeText = "Проверьте связь с сервером и попробуйте снова."
                alert.addButton(withTitle: "Закрыть")
                NSApp.activate()
                alert.runModal()
            }
        }
    }
    @objc private func wake(_ notification: Notification) { model.syncNow() }
    @objc private func quit() { NSApp.terminate(nil) }
}

private func acquireLock(for configURL: URL) throws -> FileHandle? {
    let directory = configURL.deletingLastPathComponent()
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    let fd = open(directory.appending(path: "sync.lock").path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
    guard fd >= 0 else { throw POSIXError(.EIO) }
    if flock(fd, LOCK_EX | LOCK_NB) != 0 {
        let alreadyRunning = errno == EWOULDBLOCK
        close(fd)
        if alreadyRunning { return nil }
        throw POSIXError(.EIO)
    }
    return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
}

@main
private enum Kupasok {
    @MainActor
    static func main() {
        let args = Array(CommandLine.arguments.dropFirst())
        switch args.first {
        case "select" where args.count == 1:
            runCommand { print(try await Bridge.selectList()) }
        case "once" where args.count <= 2:
            let path = configURL(args)
            runCommand {
                guard let lock = try acquireLock(for: path) else {
                    report("Приложение уже запущено. Синхронизация доступна из его меню.")
                    exit(1)
                }
                defer { try? lock.close() }
                let bridge = try Bridge(configURL: path)
                try await bridge.authorize()
                let count = try await bridge.synchronize()
                print("Синхронизация выполнена. Применено команд: \(count).")
            }
        case nil,
             "run" where args.count <= 2:
            let path = configURL(args)
            do {
                guard let lock = try acquireLock(for: path) else { return }
                let app = NSApplication.shared
                app.setActivationPolicy(.regular)
                let delegate = AppDelegate(model: SyncModel(configURL: path), showOnLaunch: args.isEmpty)
                app.delegate = delegate
                withExtendedLifetime((delegate, lock)) { app.run() }
            } catch {
                report("Не удалось запустить Купасок.")
                exit(1)
            }
        default:
            report("Команды: select, once [путь к настройкам], run [путь к настройкам].")
            exit(1)
        }
    }

    private static func configURL(_ args: [String]) -> URL {
        args.count == 2 ? URL(fileURLWithPath: args[1]) : Configuration.path
    }

    @MainActor
    private static func runCommand(_ command: @escaping @MainActor () async throws -> Void) -> Never {
        Task {
            do {
                try await command()
                exit(0)
            } catch {
                report(syncErrorMessage(error))
                exit(1)
            }
        }
        dispatchMain()
    }
}
