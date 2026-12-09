import EventKit
import SwiftUI

struct ShoppingView: View {
    @Bindable var model: ShoppingModel
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.colorScheme) private var colorScheme
    @State private var presentedEditor: ShoppingEditor.Selection?
    @State private var showConnection = false

    private let accent = Color(red: 0.11, green: 0.42, blue: 0.32)
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            header
            if model.authorization != .fullAccess {
                permission
            } else if model.listID == nil {
                listSelection
            } else {
                if let message = model.listSyncProblem ?? model.syncMessage {
                    Text(message)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 18)
                }
                shoppingList
            }
        }
        .background(Color(uiColor: .systemGroupedBackground))
        .task { await model.watch() }
        .task(id: scenePhase) {
            if scenePhase == .active { await model.watchListUploads() }
        }
        .task(id: scenePhase) {
            if scenePhase == .active {
                await model.reload(forceListUpload: true)
                await model.watchConnectivity()
            } else {
                model.pauseLabels()
            }
        }
        .sheet(isPresented: $showConnection) { ConnectionView(model: model) }
        .sheet(item: $presentedEditor) { ShoppingEditor(model: model, selection: $0) }
        .alert("Купасок", isPresented: Binding(get: { presentedEditor == nil && model.error != nil }, set: { if !$0 { model.error = nil } })) {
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
                Button {
                    Task { await model.synchronize() }
                } label: {
                    Group {
                        if model.isSynchronizing {
                            ProgressView()
                        } else {
                            Image(systemName: "arrow.clockwise").font(.title3)
                        }
                    }
                    .frame(minWidth: 44, minHeight: 44)
                }
                .foregroundStyle(accent)
                .disabled(model.isSynchronizing)
                .accessibilityLabel("Синхронизировать сейчас")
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
            let sections = model.sections
            ForEach(sections) { section in
                rowsSection(section)
            }
            if sections.isEmpty {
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
        .refreshable { await model.synchronize() }
        .overlay(alignment: .bottomTrailing) {
            Button {
                presentedEditor = ShoppingEditor.Selection(item: nil)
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

    private func rowsSection(_ section: ShoppingSection) -> some View {
        let tint = section.color(in: colorScheme)
        return Section {
            ForEach(section.items) { item in
                VStack(spacing: 0) {
                    if item.id == section.items.first?.id {
                        Rectangle().fill(tint).frame(height: 4)
                            .accessibilityLabel(section.group.name)
                            .accessibilityAddTraits(.isHeader)
                    } else {
                        Divider().padding(.leading, 44)
                    }
                    ShoppingRow(item: item, label: model.displayLabel(for: item), tint: tint) {
                        Task { await model.toggle(item) }
                    } edit: {
                        presentedEditor = ShoppingEditor.Selection(item: item)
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
}
