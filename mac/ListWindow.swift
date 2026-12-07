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
                if model.isSyncing {
                    Text("Синхронизация…")
                } else if let problem = model.problem {
                    Label(problem, systemImage: "exclamationmark.circle")
                        .foregroundStyle(.orange)
                } else if let problem = model.sectionsProblem {
                    Label(problem, systemImage: "exclamationmark.circle")
                        .foregroundStyle(.orange)
                }
                Text(model.syncSummary)
                    .foregroundStyle(.secondary)
            }
            .font(.callout)
            .accessibilityElement(children: .combine)
            Spacer(minLength: 0)
            Button(action: openSettings) {
                Image(systemName: "gearshape")
                    .frame(width: 20)
            }
            .keyboardShortcut(",", modifiers: .command)
            .accessibilityLabel("Настройки")
            .help("Настройки")
            Button {
                model.syncNow(requestAccess: true)
            } label: {
                if model.isSyncing {
                    ProgressView()
                        .controlSize(.small)
                        .frame(width: 20)
                } else {
                    Image(systemName: "arrow.clockwise")
                        .frame(width: 20)
                }
            }
            .disabled(model.isSyncing)
            .controlSize(.regular)
            .help("Синхронизировать сейчас")
            .accessibilityLabel("Синхронизировать сейчас")
        }
        .frame(minHeight: 26)
        .padding(.horizontal, 20)
        .padding(.vertical, 12)
    }
}
