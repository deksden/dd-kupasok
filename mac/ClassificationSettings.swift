import SwiftUI

struct ClassificationSettings: Decodable {
    struct Model: Decodable, Identifiable {
        let id: String
        let name: String
        let provider: String
    }

    let model: String
    let defaultModel: String
    let models: [Model]
    let catalogUnavailable: Bool
}

struct ClassificationSettingsView: View {
    let sync: SyncModel
    @State private var settings: ClassificationSettings?
    @State private var provider = ""
    @State private var model = ""
    @State private var busy = false
    @State private var error: String?
    @State private var showingRules = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            LoginSettingsView()
            Divider()
            HStack {
                Text("Классификация покупок").font(.title2.weight(.semibold))
                Spacer()
                Button("Правила покупок…") { showingRules = true }
            }
            if let settings {
                settingsForm(settings)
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
        .sheet(isPresented: $showingRules) { ShoppingRulesView(sync: sync) }
    }

    private func settingsForm(_ settings: ClassificationSettings) -> some View {
        let providers = Set(settings.models.map(\.provider)).sorted()
        let models = settings.models.filter { $0.provider == provider }
        return VStack(alignment: .leading, spacing: 12) {
            Form {
                Picker("Провайдер модели", selection: $provider) {
                    ForEach(providers, id: \.self) { Text($0).tag($0) }
                }
                Picker("Модель", selection: $model) {
                    ForEach(models) { Text($0.name).tag($0.id) }
                }
            }
            .disabled(busy)
            .onChange(of: provider) { _, newProvider in
                if !settings.models.contains(where: { $0.provider == newProvider && $0.id == model }) {
                    model = settings.models.first(where: { $0.provider == newProvider })?.id ?? ""
                }
                error = nil
            }
            Text(settings.catalogUnavailable
                 ? "Каталог OpenRouter временно недоступен."
                 : "Сервер использует выбранную модель OpenRouter для всего списка.")
                .font(.callout)
                .foregroundStyle(.secondary)
            HStack {
                Button("По умолчанию") { choose(settings.defaultModel, in: settings) }
                    .disabled(busy || model == settings.defaultModel)
                Spacer()
                if busy { ProgressView().controlSize(.small) }
                Button("Сохранить") {
                    let selection = model
                    Task { await load(save: selection) }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(busy || model == settings.model || model.isEmpty)
            }
        }
    }

    private func choose(_ model: String, in settings: ClassificationSettings) {
        self.model = model
        provider = settings.models.first(where: { $0.id == model })?.provider ?? ""
    }

    private func load(save selection: String? = nil) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        error = nil
        do {
            let response = try await sync.classificationSettings(model: selection)
            settings = response
            choose(response.model, in: response)
        } catch {
            self.error = selection == nil ? "Не удалось загрузить настройки сервера." : "Не удалось сохранить модель."
        }
    }
}
