import SwiftUI

struct ShoppingListView: View {
    @ObservedObject var model: SyncModel
    let openSettings: () -> Void

    var body: some View {
        VStack(spacing: 0) {
            purchases
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            Divider()
            footer
        }
        .background(Color(nsColor: .windowBackgroundColor))
    }

    @ViewBuilder
    private var purchases: some View {
        if let shopping = model.shopping {
            MacPurchasesView(model: shopping, isSyncing: model.isSyncing) { selection in
                model.syncNow(clearSelected: selection)
            }
        } else {
            ContentUnavailableView("Список недоступен", systemImage: "basket",
                                   description: Text(model.problem ?? "Откройте окно снова после настройки Купаска."))
        }
    }

    private var footer: some View {
        HStack(spacing: 14) {
            VStack(alignment: .leading, spacing: 4) {
                statusRow("iCloud", indicator: model.icloudIndicator)
                statusRow("Алиса", indicator: model.aliceIndicator)
                if let problem = model.problem ?? model.manualSyncProblem ?? model.sectionsProblem {
                    Label(problem, systemImage: "exclamationmark.circle")
                        .foregroundStyle(.orange)
                }
            }
            .font(.callout)
            Spacer(minLength: 0)
            Button(action: openSettings) {
                Image(systemName: "gearshape")
                    .frame(width: 20)
            }
            .keyboardShortcut(",", modifiers: .command)
            .accessibilityLabel("Настройки")
            .help("Настройки")
            Button {
                model.manualSync()
            } label: {
                if model.isManualSyncing {
                    ProgressView()
                        .controlSize(.small)
                        .frame(width: 20)
                } else {
                    Image(systemName: "arrow.clockwise")
                        .frame(width: 20)
                }
            }
            .disabled(model.isManualSyncing)
            .controlSize(.regular)
            .help("Синхронизировать сейчас")
            .accessibilityLabel("Синхронизировать сейчас")
        }
        .frame(minHeight: 26)
        .padding(.horizontal, 20)
        .padding(.vertical, 12)
    }

    private func statusRow(_ service: String, indicator: SyncModel.Indicator) -> some View {
        Label {
            Text("\(Text(service).fontWeight(.medium)) · \(Text(indicator.text).foregroundColor(.secondary))")
        } icon: {
            Image(systemName: indicator.symbol).foregroundStyle(indicator.color)
        }
        .help(indicator.help ?? indicator.text)
        .accessibilityElement(children: .combine)
    }
}
