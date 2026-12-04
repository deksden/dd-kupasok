import XCTest
@testable import Kupasok

final class ShoppingPlacementTests: XCTestCase {
    func testOnlyFinalClassificationOfEditedTextCanMoveTheItem() {
        let previousMove = Date(timeIntervalSince1970: 100)
        let reclassified = Date(timeIntervalSince1970: 200)
        let edit = ShoppingPlacement(raw: "Хлеб 2 шт", groupID: "dairy",
                                     joinedGroupAt: previousMove, awaitingLabel: true)

        func label(for raw: String, group: String, pending: Bool? = nil) -> MobileAPI.Label {
            MobileAPI.Label(raw: raw, title: raw, quantity: nil, note: nil, detail: nil,
                            groupID: group, pending: pending)
        }

        XCTAssertEqual(edit.applying(label(for: "Хлеб 1 шт", group: "bakery"), at: reclassified), edit)
        XCTAssertEqual(edit.applying(label(for: edit.raw, group: "bakery", pending: true), at: reclassified), edit)

        let sameGroup = edit.applying(label(for: edit.raw, group: "dairy"), at: reclassified)
        XCTAssertFalse(sameGroup.awaitingLabel)
        XCTAssertEqual(sameGroup.joinedGroupAt, previousMove)

        let moved = edit.applying(label(for: edit.raw, group: "bakery"), at: reclassified)
        XCTAssertFalse(moved.awaitingLabel)
        XCTAssertEqual(moved.groupID, "bakery")
        XCTAssertEqual(moved.joinedGroupAt, reclassified)
    }
}
