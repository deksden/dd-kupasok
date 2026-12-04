import SwiftUI

struct ShoppingEditor: View {
    struct Selection: Identifiable {
        let item: ShoppingReminder?
        var id: String { item?.id ?? "new" }
    }

    @Environment(\.dismiss) private var dismiss
    @State private var draft: String
    @State private var saving = false
    @State private var problem: String?

    let model: ShoppingModel
    let selection: Selection

    init(model: ShoppingModel, selection: Selection) {
        self.model = model
        self.selection = selection
        _draft = State(initialValue: selection.item?.title ?? "")
    }

    private var title: String { selection.item == nil ? "Новая покупка" : "Редактирование" }
    private var saveTitle: String { selection.item == nil ? "Добавить" : "Сохранить" }

    var body: some View {
#if os(iOS)
        NavigationStack {
            Form { fields }
                .navigationTitle(title)
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .cancellationAction) { cancelButton }
                    ToolbarItem(placement: .confirmationAction) { saveButton }
                }
        }
        .presentationDetents([.medium, .large])
        .interactiveDismissDisabled(saving)
#else
        VStack(alignment: .leading, spacing: 14) {
            Text(title).font(.headline)
            fields
            HStack {
                Spacer()
                cancelButton.keyboardShortcut(.cancelAction)
                saveButton.keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 360)
        .interactiveDismissDisabled(saving)
#endif
    }

    @ViewBuilder
    private var fields: some View {
        TextField("Например, молоко 2 бут", text: $draft)
            .accessibilityLabel("Покупка")
            .onSubmit(save)
            .disabled(saving)
        if let problem {
            Text(problem).foregroundStyle(.secondary)
        }
    }

    private var cancelButton: some View {
        Button("Отмена") { dismiss() }.disabled(saving)
    }

    private var saveButton: some View {
        Button(saveTitle, action: save).disabled(!canSave)
    }

    private var canSave: Bool {
        !saving && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && draft.unicodeScalars.count <= 180
    }

    private func save() {
        guard canSave else { return }
        saving = true
        problem = nil
        Task {
            defer { saving = false }
            let saved: Bool
            if let item = selection.item {
                saved = await model.rename(item, to: draft)
            } else {
                saved = await model.add(draft)
            }
            if saved {
                dismiss()
            } else {
                problem = model.error ?? "Покупка больше недоступна."
                model.error = nil
            }
        }
    }
}
