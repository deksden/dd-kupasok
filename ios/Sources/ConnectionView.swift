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
                        TextField("XXXX-XXXX-XXXX-XXXX", text: $code)
                            .accessibilityLabel("Код подключения")
                            .textInputAutocapitalization(.characters)
                            .autocorrectionDisabled()
                            .font(.body.monospaced())
                        Button("Подключить") {
                            Task {
                                await model.connect(code: code)
                                if model.connected { dismiss() }
                            }
                        }
                        .disabled(model.connecting || !validCode)
                    } footer: {
                        Text("На Mac выберите в меню Купаска «Подключить iPhone…» и введите полученный код.")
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
        code.filter { $0.isASCII && ($0.isLetter || $0.isNumber) }.count == 16
    }
}
