import EventKit
import SwiftUI

struct ShoppingView: View {
    @Bindable var model: ShoppingModel
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.colorScheme) private var colorScheme
    @State private var showAdd = false
    @State private var showConnection = false
    @State private var draft = ""
    @State private var saving = false

    private let accent = Color(red: 0.11, green: 0.42, blue: 0.32)
    private let unknown = MobileAPI.Group(id: "unknown", name: "Без категории", light: "#586261", dark: "#AFB9B7")

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            header
            if model.authorization != .fullAccess {
                permission
            } else if model.listID == nil {
                listSelection
            } else {
                shoppingList
            }
        }
        .background(Color(uiColor: .systemGroupedBackground))
        .task { await model.watch() }
        .task(id: scenePhase) { if scenePhase == .active { await model.reload() } }
        .sheet(isPresented: $showConnection) { ConnectionView(model: model) }
        .sheet(isPresented: $showAdd) { editor }
        .alert("Купасок", isPresented: Binding(get: { model.error != nil }, set: { if !$0 { model.error = nil } })) {
            Button("Закрыть", role: .cancel) { model.error = nil }
        } message: {
            Text(model.error ?? "")
        }
    }

    private var header: some View {
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .firstTextBaseline) {
                title
                Spacer()
                controls
            }
            VStack(alignment: .leading) {
                title
                controls
            }
        }
        .padding(.horizontal, 18)
        .padding(.top, 12)
    }

    private var title: some View {
        Text("Купить").font(.largeTitle.bold()).accessibilityAddTraits(.isHeader)
    }

    private var controls: some View {
        HStack(spacing: 12) {
            if model.listID != nil {
                Toggle("Купленные", isOn: $model.showBought)
                    .fixedSize()
                    .font(.subheadline)
                    .tint(accent)
            }
            Button {
                showConnection = true
            } label: {
                Image(systemName: model.connected ? "link.circle.fill" : "link.circle")
                    .font(.title2)
                    .frame(minWidth: 44, minHeight: 44)
            }
            .accessibilityLabel(model.connected ? "Сервер подключён" : "Подключить сервер")
            .foregroundStyle(accent)
        }
    }

    private var permission: some View {
        ContentUnavailableView {
            Label("Доступ к напоминаниям", systemImage: "checklist")
        } description: {
            Text("Купасок открывает семейный список из приложения «Напоминания».")
        } actions: {
            if model.authorization == .notDetermined {
                Button("Разрешить доступ") { Task { await model.requestAccess() } }
                    .buttonStyle(.borderedProminent)
                    .tint(accent)
            } else {
                Link("Открыть настройки", destination: URL(string: UIApplication.openSettingsURLString)!)
            }
        }
    }

    private var listSelection: some View {
        Group {
            if model.choices.isEmpty {
                ContentUnavailableView("Список «Купить» не найден", systemImage: "list.bullet",
                                       description: Text("Откройте общий список iCloud в «Напоминаниях» и вернитесь сюда."))
            } else {
                List(model.choices) { choice in
                    Button {
                        Task { await model.select(choice.id) }
                    } label: {
                        VStack(alignment: .leading, spacing: 3) {
                            Text("Купить")
                            Text(choice.source).font(.subheadline).foregroundStyle(.secondary)
                        }
                    }
                }
                .accessibilityLabel("Выбрать семейный список")
            }
        }
    }

    private var shoppingList: some View {
        List {
            let active = model.active
            let groups = model.catalog?.groups ?? [unknown]
            let known = Set(groups.map(\.id))
            let grouped = Dictionary(grouping: active) { item in
                let id = model.labels[item.title]?.groupID ?? unknown.id
                return known.contains(id) ? id : unknown.id
            }
            ForEach(groups) { group in
                if let rows = grouped[group.id] { rowsSection(rows, group: group) }
            }
            if model.showBought, !model.bought.isEmpty {
                rowsSection(model.bought, group: nil)
            } else if active.isEmpty {
                ContentUnavailableView(model.reminders.isEmpty ? "Список пока пуст" : "Всё куплено",
                                       systemImage: "basket")
                    .listRowBackground(Color.clear)
                    .listRowSeparator(.hidden)
            }
        }
        .listStyle(.insetGrouped)
        .listSectionSpacing(10)
        .scrollContentBackground(.hidden)
        .contentMargins(.bottom, 82, for: .scrollContent)
        .refreshable { await model.reload() }
        .overlay(alignment: .bottomTrailing) {
            Button {
                draft = ""
                showAdd = true
            } label: {
                Image(systemName: "plus")
                    .font(.title2.weight(.semibold))
                    .frame(width: 56, height: 56)
                    .foregroundStyle(.white)
                    .background(accent, in: Circle())
                    .shadow(color: .black.opacity(0.18), radius: 7, y: 3)
            }
            .accessibilityLabel("Добавить покупку")
            .padding(16)
        }
    }

    private func rowsSection(_ items: [ShoppingReminder], group: MobileAPI.Group?) -> some View {
        let tint = group.map { groupColor($0) } ?? accent
        return Section {
            ForEach(items) { item in
                VStack(spacing: 0) {
                    if item.id == items.first?.id {
                        if let group {
                            Rectangle().fill(tint).frame(height: 4)
                                .accessibilityLabel(group.name)
                                .accessibilityAddTraits(.isHeader)
                        } else {
                            Text("Купленные").font(.footnote.weight(.semibold)).foregroundStyle(.secondary)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(.horizontal, 12).padding(.top, 10).accessibilityAddTraits(.isHeader)
                        }
                    } else {
                        Divider().padding(.leading, 44)
                    }
                    ShoppingRow(item: item, label: model.labels[item.title], tint: tint) {
                        Task { await model.toggle(item) }
                    }
                }
                .listRowInsets(EdgeInsets())
                .listRowSeparator(.hidden)
                .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                    Button("Удалить", systemImage: "trash", role: .destructive) {
                        Task { await model.remove(item) }
                    }
                }
            }
        }
    }

    private func groupColor(_ group: MobileAPI.Group) -> Color {
        let code = (colorScheme == .dark ? group.dark : group.light).dropFirst()
        guard let rgb = UInt32(code, radix: 16) else { return .secondary }
        return Color(red: Double((rgb >> 16) & 255) / 255, green: Double((rgb >> 8) & 255) / 255,
                     blue: Double(rgb & 255) / 255)
    }

    private var editor: some View {
        NavigationStack {
            Form {
                TextField("Например, молоко 2 бут", text: $draft)
                    .accessibilityLabel("Покупка")
                    .submitLabel(.done)
                    .onSubmit(saveDraft)
            }
            .navigationTitle("Новая покупка")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Отмена") { showAdd = false }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Добавить", action: saveDraft).disabled(!canSave)
                }
            }
        }
        .presentationDetents([.medium, .large])
    }

    private var canSave: Bool {
        !saving && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && draft.unicodeScalars.count <= 180
    }

    private func saveDraft() {
        guard canSave else { return }
        saving = true
        Task {
            defer { saving = false }
            if await model.add(draft) { showAdd = false }
        }
    }
}
