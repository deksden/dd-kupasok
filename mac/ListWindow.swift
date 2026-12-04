import SwiftUI

struct ShoppingListView: View {
    @ObservedObject var model: SyncModel

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            shoppingList
            Divider()
            footer
        }
        .background(Color(nsColor: .windowBackgroundColor))
    }

    private var header: some View {
        HStack(spacing: 14) {
            Image(systemName: "basket")
                .font(.system(size: 22, weight: .medium))
                .foregroundStyle(.teal)
                .frame(width: 45, height: 45)
                .background(.teal.opacity(0.12), in: RoundedRectangle(cornerRadius: 12))
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(listTitle)
                    .font(.system(.title, design: .default, weight: .semibold))
                    .accessibilityAddTraits(.isHeader)
                Text("Локальный список из «Напоминаний»")
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 16)
    }

    @ViewBuilder
    private var shoppingList: some View {
        if let items = model.items, !items.isEmpty {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(items) { item in
                        HStack(alignment: .firstTextBaseline, spacing: 12) {
                            Image(systemName: "circle.fill")
                                .font(.system(size: 5))
                                .foregroundStyle(.tertiary)
                                .accessibilityHidden(true)
                            Text(item.title)
                                .textSelection(.enabled)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .padding(.vertical, 11)
                        Divider()
                    }
                }
                .padding(.horizontal, 22)
            }
            .accessibilityLabel("Покупки")
        } else {
            Text(model.items == nil ? "Ожидание списка" : "Покупок пока нет")
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .padding(20)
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
                }
                Text(model.syncSummary)
                    .foregroundStyle(.secondary)
            }
            .font(.callout)
            .accessibilityElement(children: .combine)
            Spacer(minLength: 0)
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
