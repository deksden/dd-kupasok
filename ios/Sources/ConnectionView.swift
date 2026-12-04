import SwiftUI

struct ConnectionView: View {
    let model: ShoppingModel
    @Environment(\.dismiss) private var dismiss
    @State private var code = ""

    var body: some View {
        NavigationStack {
            Form {
                if model.connected {
                    Section("Подключение") {
                        Label("Сервер подключён", systemImage: "checkmark.circle")
                        Button("Отключить сервер", role: .destructive) {
                            Task { await model.disconnect() }
                        }
                    }
                } else {
                    Section {
                        TextField("K7M-4PN", text: $code)
                            .accessibilityLabel("Код подключения")
                            .textInputAutocapitalization(.characters)
                            .autocorrectionDisabled()
                            .font(.body.monospaced())
                        Button("Подключить") {
                            Task {
                                await model.connect(code: normalizedCode)
                                if model.connected { dismiss() }
                            }
                        }
                        .disabled(model.connecting || !validCode)
                    } footer: {
                        Text("На Mac выберите в меню Купаска «Подключить iPhone…» и введите код из шести символов.")
                    }
                }
                if let problem = model.serverProblem { Text(problem).foregroundStyle(.secondary) }
            }
            .navigationTitle("Сервер Купаска")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("Готово") { dismiss() } }
            }
        }
    }

    private var validCode: Bool {
        let alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        return normalizedCode.count == 6 && normalizedCode.allSatisfy { alphabet.contains($0) }
    }

    private var normalizedCode: String {
        code.uppercased().filter { !$0.isWhitespace && $0 != "-" }
    }
}
