import SwiftUI

struct ShoppingRow: View {
    let item: ShoppingReminder
    let label: MobileAPI.Label?
    let tint: Color
    let action: () -> Void
    let edit: () -> Void

    var body: some View {
        HStack(spacing: 11) {
            Image(systemName: item.completed ? "checkmark.square.fill" : "square")
                .font(.system(size: 21))
                .foregroundStyle(tint)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 3) {
                Text(displayTitle)
                    .foregroundStyle(item.completed ? Color.secondary : Color.primary)
                    .strikethrough(item.completed)
                ForEach(Array(notes.enumerated()), id: \.offset) { _, note in
                    Text(note).font(.footnote).foregroundStyle(.secondary)
                }
            }
            Spacer(minLength: 6)
            if label?.quantity != nil || label?.detail != nil {
                VStack(alignment: .trailing, spacing: 3) {
                    if let quantity = label?.quantity {
                        Text(quantity)
                            .font(.subheadline.monospacedDigit().weight(.semibold))
                            .foregroundStyle(item.completed ? Color.secondary : tint)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 3)
                            .background(tint.opacity(0.09), in: RoundedRectangle(cornerRadius: 6))
                    }
                    if let detail = label?.detail {
                        Text(detail)
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: 144, alignment: .trailing)
                    }
                }
                .multilineTextAlignment(.trailing)
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
        .frame(minHeight: 44)
        .contentShape(Rectangle())
        .gesture(LongPressGesture(minimumDuration: 0.45).exclusively(before: TapGesture()).onEnded {
            switch $0 {
            case .first: edit()
            case .second: action()
            }
        })
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(.isButton)
        .accessibilityValue(item.completed ? "Куплено" : "К покупке")
        .accessibilityHint(item.completed ? "Вернуть в список" : "Отметить купленным")
        .accessibilityAction { action() }
        .accessibilityAction(named: Text("Редактировать")) { edit() }
    }

    private var displayTitle: String {
        let title = (label?.title ?? item.title)
            .precomposedStringWithCanonicalMapping.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard let first = title.first, let word = title.split(separator: " ").first,
              !word.dropFirst().contains(where: \.isUppercase) else { return title }
        return first.uppercased() + title.dropFirst()
    }

    private var notes: [String] {
        var values = label?.note.map { [$0] } ?? []
        if let notes = item.notes {
            let original = notes.split(separator: "\n", omittingEmptySubsequences: false)
                .filter { !$0.hasPrefix("Kupasok command: ") }.joined(separator: "\n")
            if !original.isEmpty, !values.contains(original) { values.append(original) }
        }
        return values
    }
}
