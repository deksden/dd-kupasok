import Foundation

struct ShoppingPlacement: Codable, Equatable {
    static let unknownGroupID = "unknown"

    let raw: String
    let groupID: String
    let joinedGroupAt: Date?
    let awaitingLabel: Bool

    func applying(_ label: MobileAPI.Label, at time: Date) -> Self {
        guard awaitingLabel, raw == label.raw, label.pending != true else { return self }
        return Self(raw: raw, groupID: label.groupID,
                    joinedGroupAt: groupID == label.groupID ? joinedGroupAt : time,
                    awaitingLabel: false)
    }
}
