import SwiftUI

struct ShoppingRules: Codable, Equatable {
    var aliases = ""
    var categories = ""
    var instructions = ""
}

struct ShoppingRulesView: View {
    let sync: SyncModel
    @Environment(\.dismiss) private var dismiss
    @State private var draft = ShoppingRules()
    @State private var saved: ShoppingRules?
    @State private var busy = false
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Правила покупок").font(.title2.bold())
            if saved != nil {
                field("Алиасы", example: "По одному правилу на строку. Например, йогурт Тёма = Тёма", text: $draft.aliases)
                field("Категории по фразе", example: "Бытовая химия и хозяйственные товары = для умывания", text: $draft.categories)
                field("Указания модели", example: "Дополнительные правила классификации и сравнения покупок", text: $draft.instructions)
            }
            if let error { Text(error).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true) }
            HStack {
                if busy { ProgressView().controlSize(.small) }
                Spacer()
                Button("Закрыть", role: .cancel) { dismiss() }.disabled(busy)
                if saved == nil && error != nil {
                    Button("Повторить") { Task { await load() } }.disabled(busy)
                } else {
                    Button("Сохранить") { Task { await load(draft) } }
                        .keyboardShortcut(.defaultAction)
                        .disabled(busy || saved == nil || draft == saved)
                }
            }
        }
        .padding(24)
        .frame(width: 560)
        .task { await load() }
    }

    private func field(_ title: String, example: String, text: Binding<String>) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.headline)
            Text(example).font(.callout).foregroundStyle(.secondary)
            TextEditor(text: text)
                .font(.body)
                .frame(height: 64)
                .padding(4)
                .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(.quaternary))
                .accessibilityLabel(title)
                .disabled(busy)
        }
    }

    private func load(_ changes: ShoppingRules? = nil) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        error = nil
        do {
            let response = try await sync.shoppingRules(changes)
            saved = response
            draft = response
            if changes != nil { dismiss() }
        } catch KupasokAPI.Failure.rejected(400) {
            self.error = "Проверьте формат правил, написание категорий и количества в алиасах."
        } catch {
            self.error = changes == nil ? "Не удалось загрузить правила." : "Не удалось сохранить правила. Правки остались в редакторе."
        }
    }
}
