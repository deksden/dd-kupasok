import SwiftUI

struct ShoppingSection: Identifiable {
    let group: MobileAPI.Group
    let items: [ShoppingReminder]

    var id: String { group.id }

    func color(in scheme: ColorScheme) -> Color {
        let code = (scheme == .dark ? group.dark : group.light).dropFirst()
        guard let rgb = UInt32(code, radix: 16) else { return .secondary }
        return Color(red: Double((rgb >> 16) & 255) / 255,
                     green: Double((rgb >> 8) & 255) / 255,
                     blue: Double(rgb & 255) / 255)
    }

    static let unclassified = MobileAPI.Group(
        id: ShoppingPlacement.unknownGroupID, name: "Без категории", light: "#586261", dark: "#AFB9B7"
    )
}
