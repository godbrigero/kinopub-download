import SwiftUI

struct LibraryRootView: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        GeometryReader { proxy in
            ZStack {
                LinearGradient(
                    colors: [
                        Color(red: 0.04, green: 0.05, blue: 0.08),
                        Color.black,
                    ],
                    startPoint: .top,
                    endPoint: .bottom
                )
                .ignoresSafeArea()

                ScrollView(.vertical) {
                    VStack(alignment: .leading, spacing: 18) {
                        if model.isLoadingLibrary {
                            HStack(spacing: 12) {
                                ProgressView()
                                    .tint(.white)
                                Text("Loading library")
                                    .foregroundStyle(.white.opacity(0.84))
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(18)
                            .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 22))
                        }

                        if let root = model.libraryRoot {
                            VStack(alignment: .leading, spacing: 12) {
                                Text(root.displayName)
                                    .font(.system(size: 34, weight: .bold, design: .rounded))
                                    .foregroundStyle(.white)

                                LibraryNodeStack(node: root)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                        } else {
                        VStack(alignment: .leading, spacing: 10) {
                            Text("No Library Yet")
                                .font(.headline)
                                .foregroundStyle(.white)
                            Text("Join the Kinopub Pi hotspot and wait for Bonjour discovery to find the worker.")
                                .foregroundStyle(.white.opacity(0.68))
                        }
                            .padding(18)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 22))
                        }

                        if let errorMessage = model.errorMessage {
                            VStack(alignment: .leading, spacing: 10) {
                                Text("Error")
                                    .font(.headline)
                                    .foregroundStyle(.red)
                                Text(errorMessage)
                                    .font(.footnote)
                                    .foregroundStyle(.white.opacity(0.84))
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                            .padding(18)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(Color.red.opacity(0.16), in: RoundedRectangle(cornerRadius: 22))
                        }
                    }
                    .frame(width: max(0, proxy.size.width - 40), alignment: .leading)
                    .padding(.horizontal, 20)
                    .padding(.top, 10)
                    .padding(.bottom, 120)
                }
            }
        }
        .overlay {
            if model.isPreparingPlayback {
                ProgressView(model.playbackPreparationMessage)
                    .padding(20)
                    .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 12))
            }
        }
        .refreshable {
            await model.loadLibrary()
        }
        .navigationTitle("Library")
        .navigationBarTitleDisplayMode(.inline)
    }
}

struct LibraryNodeStack: View {
    @EnvironmentObject private var model: AppModel
    let node: LibraryNode

    var body: some View {
        ForEach(node.children ?? []) { child in
            if child.isFolder {
                NavigationLink {
                    FolderView(node: child)
                } label: {
                    FolderRow(node: child)
                }
                .buttonStyle(.plain)
            } else {
                Button {
                    Task {
                        await model.preparePlayback(for: child)
                    }
                } label: {
                    VideoRow(node: child)
                }
                .buttonStyle(.plain)
            }
        }
    }
}

private struct FolderRow: View {
    let node: LibraryNode

    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: "folder.fill")
                .foregroundStyle(Color(red: 0.15, green: 0.70, blue: 0.48))
                .font(.title3)
            VStack(alignment: .leading, spacing: 4) {
                Text(node.displayName)
                    .font(.headline)
                    .foregroundStyle(.white)
                    .multilineTextAlignment(.leading)
                    .fixedSize(horizontal: false, vertical: true)
                Text(node.relativePath)
                    .font(.footnote)
                    .foregroundStyle(.white.opacity(0.54))
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Spacer(minLength: 12)
            Image(systemName: "chevron.right")
                .foregroundStyle(.white.opacity(0.35))
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 20))
        .contentShape(RoundedRectangle(cornerRadius: 20))
    }
}

private struct VideoRow: View {
    let node: LibraryNode

    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: "play.rectangle.fill")
                .foregroundStyle(.white)
                .font(.title3)
            VStack(alignment: .leading, spacing: 4) {
                Text(node.displayName)
                    .font(.headline)
                    .foregroundStyle(.white)
                    .multilineTextAlignment(.leading)
                    .fixedSize(horizontal: false, vertical: true)
                Text(node.relativePath)
                    .font(.footnote)
                    .foregroundStyle(.white.opacity(0.54))
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Spacer(minLength: 12)
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(red: 0.09, green: 0.14, blue: 0.20), in: RoundedRectangle(cornerRadius: 20))
        .contentShape(RoundedRectangle(cornerRadius: 20))
    }
}

struct FolderView: View {
    let node: LibraryNode

    var body: some View {
        GeometryReader { proxy in
            ZStack {
                LinearGradient(
                    colors: [
                        Color(red: 0.04, green: 0.05, blue: 0.08),
                        Color.black,
                    ],
                    startPoint: .top,
                    endPoint: .bottom
                )
                .ignoresSafeArea()

                ScrollView(.vertical) {
                    VStack(alignment: .leading, spacing: 12) {
                        LibraryNodeStack(node: node)
                    }
                    .frame(width: max(0, proxy.size.width - 40), alignment: .leading)
                    .padding(.horizontal, 20)
                    .padding(.top, 10)
                    .padding(.bottom, 120)
                }
            }
        }
        .navigationTitle(node.displayName)
        .navigationBarTitleDisplayMode(.inline)
    }
}

struct OfflineLibraryView: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        GeometryReader { proxy in
            ZStack {
                LinearGradient(
                    colors: [
                        Color(red: 0.04, green: 0.05, blue: 0.08),
                        Color.black,
                    ],
                    startPoint: .top,
                    endPoint: .bottom
                )
                .ignoresSafeArea()

                ScrollView(.vertical) {
                    VStack(alignment: .leading, spacing: 18) {
                        VStack(alignment: .leading, spacing: 8) {
                            Text("Offline")
                                .font(.system(size: 34, weight: .bold, design: .rounded))
                                .foregroundStyle(.white)
                            Text("Completed phone downloads stay available here for up to 5 days.")
                                .foregroundStyle(.white.opacity(0.68))
                        }

                        if model.offlineEntries.isEmpty {
                            VStack(alignment: .leading, spacing: 10) {
                                Text("No Offline Titles Yet")
                                    .font(.headline)
                                    .foregroundStyle(.white)
                                Text("Start something from the Pi library and let the phone finish caching it in the foreground.")
                                    .foregroundStyle(.white.opacity(0.68))
                            }
                            .padding(18)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 22))
                        } else {
                            ForEach(model.offlineEntries) { entry in
                                Button {
                                    model.prepareOfflinePlayback(for: entry)
                                } label: {
                                    OfflineVideoRow(entry: entry)
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                    .frame(width: max(0, proxy.size.width - 40), alignment: .leading)
                    .padding(.horizontal, 20)
                    .padding(.top, 10)
                    .padding(.bottom, 120)
                }
            }
        }
        .navigationTitle("Offline")
        .navigationBarTitleDisplayMode(.inline)
        .onAppear {
            model.refreshOfflineLibrary()
        }
    }
}

private struct OfflineVideoRow: View {
    let entry: CachedVideoEntry

    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: "arrow.down.circle.fill")
                .foregroundStyle(Color(red: 0.15, green: 0.82, blue: 0.56))
                .font(.title3)
            VStack(alignment: .leading, spacing: 4) {
                Text(entry.title)
                    .font(.headline)
                    .foregroundStyle(.white)
                    .multilineTextAlignment(.leading)
                    .fixedSize(horizontal: false, vertical: true)
                Text(entry.relativePath)
                    .font(.footnote)
                    .foregroundStyle(.white.opacity(0.54))
                    .lineLimit(1)
                    .truncationMode(.middle)
                Text("\(ByteCountFormatter.string(fromByteCount: entry.byteSize, countStyle: .file)) · cached on this iPhone")
                    .font(.caption)
                    .foregroundStyle(.white.opacity(0.48))
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(red: 0.08, green: 0.16, blue: 0.18), in: RoundedRectangle(cornerRadius: 20))
        .contentShape(RoundedRectangle(cornerRadius: 20))
    }
}

#Preview {
    NavigationStack {
        LibraryRootView()
            .environmentObject(AppModel())
    }
}
