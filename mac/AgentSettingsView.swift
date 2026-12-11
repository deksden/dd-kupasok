import AppKit
import SwiftUI

struct AgentSettingsAPI: Sendable {
    struct Connection: Decodable, Identifiable {
        let id: String
        let agent: String
        let list: String
        let authorizedBy: String
        let connectedAt: TimeInterval?
    }

    private struct Connections: Decodable { let connections: [Connection] }
    private struct Selection: Encodable { let id: String }
    private struct WebsiteLogin: Decodable { let ticket: String }

    let transport: KupasokAPI
    let token: String

    func connections() async throws -> [Connection] {
        let result: Connections = try await transport.post("kupasok/agents/api/list", token: token)
        return result.connections
    }

    func websiteLoginURL() async throws -> URL {
        let login: WebsiteLogin = try await transport.post("kupasok/agents/api/open", token: token)
        let endpoint = transport.server.appending(path: "kupasok/agents/open")
        var address = URLComponents(url: endpoint, resolvingAgainstBaseURL: false)
        address?.fragment = login.ticket
        guard let url = address?.url else { throw URLError(.badURL) }
        return url
    }

    func code() async throws -> KupasokAPI.PairingCode {
        try await transport.post("kupasok/agents/api/code", token: token)
    }

    func disconnect(_ id: String) async throws -> [Connection] {
        let body = try JSONEncoder().encode(Selection(id: id))
        let result: Connections = try await transport.post("kupasok/agents/api/disconnect", token: token, body: body)
        return result.connections
    }
}

struct AgentSettingsView: View {
    let sync: SyncModel
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @State private var connections: [AgentSettingsAPI.Connection]?
    @State private var loginCode: String?
    @State private var loginDeadline: Date?
    @State private var busy = false
    @State private var problem: String?
    @State private var selected: AgentSettingsAPI.Connection?

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Агенты").font(.title2.weight(.semibold))
            if let connections, !connections.isEmpty {
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        ForEach(connections) { connection in
                            connectionRow(connection)
                        }
                    }
                }
                .frame(maxHeight: 230)
            } else if connections != nil {
                Text("Подключённых агентов пока нет.").foregroundStyle(.secondary)
            } else if busy {
                ProgressView("Загрузка подключений…")
            }

            if let problem {
                Text(problem).foregroundStyle(.red)
            }
            Divider()
            accessToWebsite
            HStack {
                Button("Обновить") { Task { await reload() } }.disabled(busy)
                Spacer()
                Button("Готово") { dismiss() }.keyboardShortcut(.defaultAction)
            }
        }
        .padding(24)
        .frame(width: 510, alignment: .leading)
        .task { await reload() }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            Task { await reload() }
        }
        .alert("Отключить агента?", isPresented: Binding(
            get: { selected != nil },
            set: { if !$0 { selected = nil } }
        ), presenting: selected) { connection in
            Button("Отмена", role: .cancel) {}
            Button("Отключить", role: .destructive) { Task { await disconnect(connection) } }
        } message: { connection in
            Text("\(connection.agent) потеряет доступ к списку «\(connection.list)».")
        }
    }

    private var accessToWebsite: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Подключение на сайте").font(.headline)
            Text("Для входа в другом браузере можно получить код.")
                .foregroundStyle(.secondary)
            if let loginCode, let loginDeadline, loginDeadline > Date() {
                HStack {
                    Text(loginCode).font(.title3.monospaced()).textSelection(.enabled)
                    Button("Скопировать код") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(loginCode, forType: .string)
                    }
                }
                Text("Действует до \(loginDeadline.formatted(date: .omitted, time: .shortened)).")
                    .font(.callout).foregroundStyle(.secondary)
            }
            HStack {
                Button("Открыть сайт") { Task { await signInOnWebsite() } }
                    .buttonStyle(.borderedProminent)
                    .disabled(busy)
                Button("Получить код") { Task { await issueCode() } }.disabled(busy)
            }
        }
    }

    private func connectionRow(_ connection: AgentSettingsAPI.Connection) -> some View {
        HStack(alignment: .top) {
            VStack(alignment: .leading, spacing: 3) {
                Text(connection.agent).font(.headline)
                Text("Список «\(connection.list)»")
                Text("Доступ выдал \(connection.authorizedBy)")
                if let connectedAt = connection.connectedAt {
                    Text(Date(timeIntervalSince1970: connectedAt).formatted(date: .abbreviated, time: .shortened))
                        .foregroundStyle(.secondary)
                } else {
                    Text("Дата подключения неизвестна").foregroundStyle(.secondary)
                }
            }
            Spacer()
            Button("Отключить", role: .destructive) { selected = connection }.disabled(busy)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func reload() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        problem = nil
        do { connections = try await sync.agentAccess().connections() }
        catch { problem = "Не удалось загрузить подключения." }
    }

    private func signInOnWebsite() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        problem = nil
        do { openURL(try await sync.agentAccess().websiteLoginURL()) }
        catch { problem = "Не удалось войти на сайт Купаска. Попробуйте ещё раз." }
    }

    private func issueCode() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        problem = nil
        do {
            let issued = try await sync.agentAccess().code()
            loginCode = issued.code
            loginDeadline = Date().addingTimeInterval(TimeInterval(issued.expiresIn))
        } catch {
            problem = "Не удалось получить код для входа."
        }
    }

    private func disconnect(_ connection: AgentSettingsAPI.Connection) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        problem = nil
        do { connections = try await sync.agentAccess().disconnect(connection.id) }
        catch { problem = "Не удалось отключить агента. Обновите список и попробуйте снова." }
    }
}
