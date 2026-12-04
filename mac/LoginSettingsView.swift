import AppKit
import ServiceManagement
import SwiftUI

struct LoginSettingsView: View {
    @State private var status = SMAppService.mainApp.status
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Toggle("Запускать Купасок при входе в macOS", isOn: Binding(
                get: { status == .enabled || status == .requiresApproval },
                set: setLaunchAtLogin
            ))
            if status == .requiresApproval {
                Text("Подтвердите автозапуск в Системных настройках.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                Button("Открыть объекты входа") {
                    SMAppService.openSystemSettingsLoginItems()
                }
            }
            if let error {
                Text(error).font(.callout).foregroundStyle(.red)
            }
        }
        .onAppear { status = SMAppService.mainApp.status }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            status = SMAppService.mainApp.status
        }
    }

    private func setLaunchAtLogin(_ enabled: Bool) {
        let service = SMAppService.mainApp
        defer { status = service.status }
        do {
            if enabled {
                try service.register()
            } else {
                try service.unregister()
            }
            error = nil
        } catch {
            self.error = "Не удалось изменить автозапуск. \(error.localizedDescription)"
        }
    }
}
