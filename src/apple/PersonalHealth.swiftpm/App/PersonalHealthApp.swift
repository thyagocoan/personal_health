import SwiftUI

@main
@MainActor
struct PersonalHealthApp: App {
    @StateObject private var model = HealthModel()
    @Environment(\.scenePhase) private var scenePhase

    var body: some Scene {
        WindowGroup {
            HealthRootView(model: model)
                .task { await model.restoreConnection() }
                .overlay {
                    if scenePhase != .active {
                        Color(uiColor: .systemBackground).ignoresSafeArea()
                    }
                }
        }
    }
}
