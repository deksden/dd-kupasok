import Foundation

struct ShoppingReminder: Identifiable, Equatable, Sendable {
    let id: String
    let title: String
    let notes: String?
    let completed: Bool
    let completionDate: Date?
    let creationDate: Date?
}
