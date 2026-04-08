import SwiftUI

struct RootView: View {
    @EnvironmentObject private var model: AppModel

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
        }
        .tint(Color(red: 0.15, green: 0.70, blue: 0.48))
        .toolbarBackground(.visible, for: .tabBar)
        .toolbarColorScheme(.dark, for: .tabBar)
        .task {
            model.startIfNeeded()
        }
        .fullScreenCover(item: $model.activeSession) { session in
            PlayerView(session: session)
                .environmentObject(model)
        }
    }
}

#Preview {
    RootView()
        .environmentObject(AppModel())
}
