import SwiftUI

struct ClassificationSettings: Decodable {
    struct Selection: Encodable {
        let model: String
        let fallbackModels: [String]
    }

    struct Model: Decodable, Identifiable {
        let id: String
        let name: String
        let provider: String
    }

    let model: String
    let defaultModel: String
    let models: [Model]
    let fallbackModels: [String]?
    let catalogUnavailable: Bool
    let managedByHub: Bool?
}

struct ClassificationSettingsView: View {
    let sync: SyncModel
    @State private var settings: ClassificationSettings?
    @State private var provider = ""
    @State private var model = ""
    @State private var fallbacks = ["", ""]
    @State private var busy = false
    @State private var error: String?
    @State private var showingRules = false
    @State private var showingAgents = false
    @State private var autoClear: Bool?
    @State private var savingAutoClear = false
    @State private var autoClearError: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            LoginSettingsView()
            Button("Агенты…") { showingAgents = true }
            Toggle("Очищать купленные на следующий день", isOn: Binding(
                get: { autoClear ?? false },
                set: { enabled in Task { await loadAutoClear(save: enabled) } }
            ))
            .disabled(autoClear == nil || savingAutoClear)
            .help("По времени Калининграда, когда Купасок на Mac синхронизируется с сервером")
            if let autoClearError {
                HStack {
                    Text(autoClearError).foregroundStyle(.red)
                    Button("Повторить") { Task { await loadAutoClear() } }.disabled(savingAutoClear)
                }
            }
            Divider()
            HStack {
                Text("Классификация покупок").font(.title2.weight(.semibold))
                Spacer()
                Button("Правила покупок…") { showingRules = true }
            }
            if let settings {
                if settings.managedByHub == true {
                    Text("Основную и резервные модели выбирает CPA Hub.")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                } else {
                    settingsForm(settings)
                }
            } else if error == nil {
                ProgressView("Загрузка настроек…")
            }
            if let error {
                Text(error).foregroundStyle(.red)
                if settings == nil {
                    Button("Повторить") { Task { await load() } }.disabled(busy)
                }
            }
        }
        .padding(24)
        .frame(width: 480, alignment: .leading)
        .task { await load() }
        .task { await loadAutoClear() }
        .sheet(isPresented: $showingRules) { ShoppingRulesView(sync: sync) }
        .sheet(isPresented: $showingAgents) { AgentSettingsView(sync: sync) }
    }

    private func settingsForm(_ settings: ClassificationSettings) -> some View {
        let providers = Set(settings.models.map(\.provider)).sorted()
        let models = settings.models.filter { $0.provider == provider }
        let selectedBackups = fallbacks.filter { !$0.isEmpty && $0 != model }
        return VStack(alignment: .leading, spacing: 12) {
            Form {
                Picker("Провайдер модели", selection: $provider) {
                    ForEach(providers, id: \.self) { Text($0).tag($0) }
                }
                Picker("Основная модель", selection: $model) {
                    ForEach(models) { Text($0.name).tag($0.id) }
                }
                ForEach(fallbacks.indices, id: \.self) { index in
                    let other = fallbacks[1 - index]
                    Picker("Резерв \(index + 1)", selection: $fallbacks[index]) {
                        Text("Нет").tag("")
                        ForEach(settings.models.filter { $0.id != model && $0.id != other }) {
                            Text($0.name).tag($0.id)
                        }
                    }
                }
            }
            .disabled(busy)
            .onChange(of: provider) { _, newProvider in
                if !settings.models.contains(where: { $0.provider == newProvider && $0.id == model }) {
                    model = settings.models.first(where: { $0.provider == newProvider })?.id ?? ""
                }
                error = nil
            }
            .onChange(of: model) { _, primary in
                if let duplicate = fallbacks.firstIndex(of: primary) {
                    fallbacks[duplicate] = ""
                }
            }
            Text(settings.catalogUnavailable
                 ? "Каталог OpenRouter временно недоступен."
                 : "Если основная модель недоступна, сервер пробует резервы по порядку.")
                .font(.callout)
                .foregroundStyle(.secondary)
            HStack {
                Button("По умолчанию") {
                    choose(settings.defaultModel, in: settings)
                    fallbacks = ["", ""]
                }
                .disabled(busy || (model == settings.defaultModel && selectedBackups.isEmpty))
                Spacer()
                if busy { ProgressView().controlSize(.small) }
                Button("Сохранить") {
                    let selection = ClassificationSettings.Selection(model: model, fallbackModels: selectedBackups)
                    Task { await load(save: selection) }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(busy || model.isEmpty || (model == settings.model && selectedBackups == (settings.fallbackModels ?? [])))
            }
        }
    }

    private func choose(_ model: String, in settings: ClassificationSettings) {
        self.model = model
        provider = settings.models.first(where: { $0.id == model })?.provider ?? ""
    }

    private func load(save selection: ClassificationSettings.Selection? = nil) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        error = nil
        do {
            let response = try await sync.classificationSettings(selection: selection)
            settings = response
            choose(response.model, in: response)
            fallbacks = Array(((response.fallbackModels ?? []) + ["", ""]).prefix(2))
        } catch {
            self.error = selection == nil ? "Не удалось загрузить настройки сервера." : "Не удалось сохранить модель."
        }
    }

    private func loadAutoClear(save selection: Bool? = nil) async {
        guard !savingAutoClear else { return }
        savingAutoClear = true
        defer { savingAutoClear = false }
        do {
            autoClear = try await sync.purchaseSettings(autoClear: selection).autoClear
            autoClearError = nil
        } catch {
            autoClearError = selection == nil ? "Не удалось загрузить автоочистку." : "Не удалось сохранить автоочистку."
        }
    }
}
