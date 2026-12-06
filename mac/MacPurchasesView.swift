import EventKit
import SwiftUI

struct MacPurchasesView: View {
    @Bindable var model: ShoppingModel
    let isSyncing: Bool
    let clearPurchased: (Set<String>) -> Void
    @Environment(\.colorScheme) private var colorScheme
    @State private var editor: ShoppingEditor.Selection?
    @State private var clearSelection = Set<String>()
    @State private var confirmingClear = false

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("Купить").font(.title.bold()).accessibilityAddTraits(.isHeader)
                Spacer()
                Toggle("Купленные", isOn: $model.showBought)
                    .toggleStyle(.checkbox)
                    .disabled(model.listID == nil)
                if !model.bought.isEmpty {
                    Button("Очистить…") {
                        clearSelection = Set(model.bought.map(\.id))
                        confirmingClear = true
                    }
                        .help("Убрать купленные из списка")
                        .disabled(isSyncing)
                }
                Button {
                    editor = ShoppingEditor.Selection(item: nil)
                } label: {
                    Image(systemName: "plus")
                        .accessibilityLabel("Добавить покупку")
                }
                .keyboardShortcut("n", modifiers: .command)
                .help("Добавить покупку")
                .disabled(model.listID == nil || model.authorization != .fullAccess)
            }
            .padding(16)
            Divider()
            content
        }
        .task { await model.reload() }
        .task { await model.watch() }
        .task { await model.watchConnectivity() }
        .sheet(item: $editor) { ShoppingEditor(model: model, selection: $0) }
        .confirmationDialog("Убрать купленные из «Купить»?", isPresented: $confirmingClear,
                            titleVisibility: .visible, presenting: clearSelection) { selection in
            Button("Очистить купленные", role: .destructive) { clearPurchased(selection) }
            Button("Отмена", role: .cancel) { }
        } message: { _ in
            Text("Название и время каждой покупки сохранятся на сервере.")
        }
        .alert("Купасок", isPresented: Binding(get: { editor == nil && model.error != nil },
                                              set: { if !$0 { model.error = nil } })) {
            Button("Закрыть", role: .cancel) { model.error = nil }
        } message: {
            Text(model.error ?? "")
        }
    }

    @ViewBuilder
    private var content: some View {
        if model.authorization != .fullAccess {
            ContentUnavailableView {
                Label("Доступ к «Напоминаниям»", systemImage: "checklist")
            } description: {
                Text("Для работы со списком разрешите доступ к «Напоминаниям» в Системных настройках.")
            } actions: {
                Button("Проверить доступ") { Task { await model.requestAccess() } }
            }
        } else if model.listID == nil {
            ContentUnavailableView("Список «Купить» недоступен", systemImage: "basket")
        } else if model.sections.isEmpty {
            ContentUnavailableView(model.reminders.isEmpty ? "Список пока пуст" : "Всё куплено",
                                   systemImage: "basket")
        } else {
            List {
                ForEach(model.sections) { section in
                    rows(section)
                }
            }
            .listStyle(.inset)
            .scrollContentBackground(.hidden)
        }
    }

    private func rows(_ section: ShoppingSection) -> some View {
        let color = section.color(in: colorScheme)
        return Section {
            ForEach(section.items) { item in
                VStack(spacing: 0) {
                    if item.id == section.items.first?.id {
                        Rectangle().fill(color).frame(height: 4)
                            .accessibilityLabel(section.group.name)
                            .accessibilityAddTraits(.isHeader)
                    }
                    ShoppingRow(item: item, label: model.displayLabel(for: item), tint: color) {
                        Task { await model.toggle(item) }
                    } edit: {
                        openEditor(item)
                    }
                }
                .listRowInsets(EdgeInsets())
                .swipeActions(edge: .trailing, allowsFullSwipe: false) { deleteButton(item) }
                .contextMenu {
                    Button("Редактировать", systemImage: "pencil") { openEditor(item) }
                    deleteButton(item)
                }
            }
        }
    }

    private func openEditor(_ item: ShoppingReminder) {
        editor = ShoppingEditor.Selection(item: item)
    }

    private func deleteButton(_ item: ShoppingReminder) -> some View {
        Button("Удалить", systemImage: "trash", role: .destructive) {
            Task { await model.remove(item) }
        }
    }
}
