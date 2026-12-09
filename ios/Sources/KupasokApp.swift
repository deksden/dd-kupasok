import SwiftUI

@main
struct KupasokApp: App {
    @State private var model = ShoppingModel(
        store: ReminderStore(),
        api: MobileAPI(transport: KupasokAPI(server: URL(string: "https://dd-bloggy.exe.xyz")!)),
        credential: DeviceCredential(service: "dev.deksden.kupasok.ios"),
        defaults: .standard,
        listQueueURL: .applicationSupportDirectory.appending(path: "list-sync.json")
    )

    var body: some Scene {
        WindowGroup {
            ShoppingView(model: model)
        }
    }
}
