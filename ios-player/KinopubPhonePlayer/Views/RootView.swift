import SwiftUI

struct RootView: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.scenePhase) private var scenePhase
    private let isRunningTests = ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil

    var body: some View {
        TabView {
            ConnectView()
            .tabItem {
                    Label("Connect", systemImage: "cable.connector")
                }

            NavigationStack {
                LibraryRootView()
            }
            .tabItem {
                Label("Library", systemImage: "play.rectangle")
            }

            NavigationStack {
                OfflineLibraryView()
            }
            .tabItem {
                Label("Offline", systemImage: "arrow.down.circle")
            }
        }
        .tint(Color(red: 0.15, green: 0.70, blue: 0.48))
        .toolbarBackground(.visible, for: .tabBar)
        .toolbarColorScheme(.dark, for: .tabBar)
        .task {
            if !isRunningTests {
                model.startIfNeeded()
            }
            model.setAppIsForeground(scenePhase == .active)
        }
        .onChange(of: scenePhase) {
            model.setAppIsForeground(scenePhase == .active)
        }
        .fullScreenCover(item: $model.activeSession) { session in
            PlayerView(session: session)
                .id(session.id)
                .environmentObject(model)
        }
    }
}

#Preview {
    RootView()
        .environmentObject(AppModel())
}
