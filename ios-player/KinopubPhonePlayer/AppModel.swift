import Combine
import Foundation

protocol ControlServing: AnyObject {
    var onStatusText: ((String) -> Void)? { get set }
    var onWorkerConnected: ((String) -> Void)? { get set }
    var onWorkerDisconnected: ((String) -> Void)? { get set }
    func start()
    func restart()
    func stop()
}

extension ControlServer: ControlServing {}

protocol PlaybackPositionStoring: AnyObject {
    func position(for itemID: String) -> Double?
    func setPosition(_ seconds: Double?, for itemID: String)
}

protocol VideoCacheStoring: AnyObject {
    func cleanupExpired()
    func cachedFileURL(itemID: String, sourceSignature: String) -> URL?
    func latestEntry(for itemID: String) -> CachedVideoEntry?
    func markAccess(itemID: String, sourceSignature: String)
    func startPartialDownload(detail: ItemDetailResponse, sourceSignature: String) throws -> URL
    func updatePartialDownload(itemID: String, sourceSignature: String, byteSize: Int64)
    func finalizePartialDownload(itemID: String, sourceSignature: String) throws -> URL
    func completeEntries() -> [CachedVideoEntry]
}

typealias WorkerClientFactory = (URL) -> any WorkerServing

final class UserDefaultsPlaybackPositionStore: PlaybackPositionStoring {
    private let defaults: UserDefaults
    private let key: String

    init(defaults: UserDefaults = .standard, key: String = "playbackPositions") {
        self.defaults = defaults
        self.key = key
    }

    func position(for itemID: String) -> Double? {
        positions()[itemID]
    }

    func setPosition(_ seconds: Double?, for itemID: String) {
        var values = positions()
        if let seconds {
            values[itemID] = seconds
        } else {
            values.removeValue(forKey: itemID)
        }
        defaults.set(values, forKey: key)
    }

    private func positions() -> [String: Double] {
        guard let raw = defaults.dictionary(forKey: key) else {
            return [:]
        }

        var result: [String: Double] = [:]
        for (key, value) in raw {
            if let number = value as? Double {
                result[key] = number
            } else if let number = value as? NSNumber {
                result[key] = number.doubleValue
            }
        }
        return result
    }
}

@MainActor
final class AppModel: ObservableObject {
    @Published var connectionHeadline = "Starting discovery"
    @Published var connectionDetail = "Join the Kinopub Pi hotspot and the app will find the worker automatically."
    @Published var workerHost: String?
    @Published var manualWorkerHost = UserDefaults.standard.string(forKey: "manualWorkerHost") ?? ""
    @Published var activeConnectionMode: String = "Bonjour Discovery"
    @Published var libraryRoot: LibraryNode?
    @Published var offlineEntries: [CachedVideoEntry] = []
    @Published var isLoadingLibrary = false
    @Published var isPreparingPlayback = false
    @Published var playbackPreparationMessage = "Preparing stream"
    @Published var activeSession: PlayerSession?
    @Published var errorMessage: String?

    private let controlServer: any ControlServing
    private let cacheStore: any VideoCacheStoring
    private let playbackPositionStore: any PlaybackPositionStoring
    private let workerClientFactory: WorkerClientFactory

    private var started = false
    private var isAppForeground = true
    private var probeTask: Task<Void, Never>?
    private var cacheTasks: [String: Task<Void, Never>] = [:]
    private var reconnectTask: Task<Void, Never>?
    private var initialPlaybackTask: Task<Void, Never>?
    private var activePlaybackRequestID: UUID?
    private var activePlaybackRequestItemID: String?

    init(
        controlServer: any ControlServing = ControlServer(),
        cacheStore: any VideoCacheStoring = VideoCacheStore(),
        playbackPositionStore: any PlaybackPositionStoring = UserDefaultsPlaybackPositionStore(),
        workerClientFactory: @escaping WorkerClientFactory = { WorkerClient(baseURL: $0) }
    ) {
        self.controlServer = controlServer
        self.cacheStore = cacheStore
        self.playbackPositionStore = playbackPositionStore
        self.workerClientFactory = workerClientFactory
    }

    func startIfNeeded() {
        guard !started else { return }
        started = true
        cacheStore.cleanupExpired()
        refreshOfflineLibrary()

        controlServer.onStatusText = { [weak self] text in
            Task { @MainActor in
                self?.connectionHeadline = text
            }
        }
        controlServer.onWorkerConnected = { [weak self] host in
            Task { @MainActor in
                self?.workerHost = host
                self?.activeConnectionMode = "Bonjour Discovery"
                self?.connectionDetail = "Kinopub Pi is reachable at \(host):8877 on the hotspot."
                await self?.loadLibrary()
            }
        }
        controlServer.onWorkerDisconnected = { [weak self] _ in
            Task { @MainActor in
                if self?.activeConnectionMode == "Bonjour Discovery" {
                    self?.workerHost = nil
                }
                self?.connectionDetail = "Join the Kinopub Pi hotspot, then reopen the app or retry discovery."
                self?.libraryRoot = nil
            }
        }
        controlServer.start()
        probeTask = Task { [weak self] in
            await self?.probeLoop()
        }
    }

    func setAppIsForeground(_ isForeground: Bool) {
        isAppForeground = isForeground
        if !isForeground {
            cancelCacheTasks()
        }
    }

    func workerBaseURL() -> URL? {
        guard let workerHost else { return nil }
        let host = workerHost.contains(":") && !workerHost.hasPrefix("[") ? "[\(workerHost)]" : workerHost
        return URL(string: "http://\(host):8877/")
    }

    func useManualWorkerHost() async {
        let trimmed = manualWorkerHost.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        UserDefaults.standard.set(trimmed, forKey: "manualWorkerHost")
        workerHost = trimmed
        activeConnectionMode = "Manual Fallback"
        connectionHeadline = "Using fallback worker host"
        connectionDetail = "Connecting straight to \(trimmed):8877 because Bonjour discovery was bypassed."
        await loadLibrary()
    }

    func clearManualWorkerHost() {
        manualWorkerHost = ""
        UserDefaults.standard.removeObject(forKey: "manualWorkerHost")
        if activeConnectionMode == "Manual Fallback" {
            workerHost = nil
            libraryRoot = nil
            connectionDetail = "Join the Kinopub Pi hotspot and the app will find the worker automatically."
            activeConnectionMode = "Bonjour Discovery"
        }
    }

    func retryDiscovery() {
        errorMessage = nil
        if activeConnectionMode == "Bonjour Discovery" {
            workerHost = nil
            libraryRoot = nil
        }
        connectionHeadline = "Retrying discovery"
        connectionDetail = "Scanning the current hotspot for Kinopub Pi."
        controlServer.restart()
    }

    func loadLibrary() async {
        guard let baseURL = workerBaseURL() else { return }
        isLoadingLibrary = true
        defer { isLoadingLibrary = false }

        do {
            let response = try await workerClientFactory(baseURL).fetchLibraryTree()
            libraryRoot = response.root
            errorMessage = nil
        } catch {
            libraryRoot = nil
            errorMessage = error.localizedDescription
        }
    }

    func refreshOfflineLibrary() {
        cacheStore.cleanupExpired()
        offlineEntries = cacheStore.completeEntries().sorted {
            if $0.lastAccessedAt == $1.lastAccessedAt {
                return $0.title.localizedCaseInsensitiveCompare($1.title) == .orderedAscending
            }
            return $0.lastAccessedAt > $1.lastAccessedAt
        }
    }

    func preparePlayback(for node: LibraryNode) async {
        guard let baseURL = workerBaseURL() else {
            errorMessage = "The Pi worker is not connected."
            return
        }
        if isPreparingPlayback, activePlaybackRequestItemID == node.itemID {
            return
        }

        cancelReconnectTask()
        initialPlaybackTask?.cancel()
        let requestID = UUID()
        activePlaybackRequestID = requestID
        activePlaybackRequestItemID = node.itemID
        isPreparingPlayback = true
        playbackPreparationMessage = "Preparing stream"
        let session = makeLoadingSession(for: node)
        activeSession = session
        errorMessage = nil

        do {
            let client = workerClientFactory(baseURL)
            let detail = try await client.fetchItemDetail(itemID: node.itemID)
            guard activePlaybackRequestID == requestID else { return }
            session.updateDetail(detail)
            if let cachedURL = cacheStore.cachedFileURL(itemID: detail.itemID, sourceSignature: detail.sourceSignature) {
                session.noteCachedFile(cachedURL)
            }
            errorMessage = nil
            refreshOfflineLibrary()
            playbackPreparationMessage = "Starting stream from Pi"
            isPreparingPlayback = false
            activePlaybackRequestID = nil
            activePlaybackRequestItemID = nil
            beginInitialPlaybackAttach(for: session, baseURL: baseURL, startingMessage: "Starting stream from Pi")
        } catch {
            guard activePlaybackRequestID == requestID else { return }
            session.playbackState = .failed
            errorMessage = error.localizedDescription
            activePlaybackRequestID = nil
            activePlaybackRequestItemID = nil
            isPreparingPlayback = false
        }
    }

    func prepareOfflinePlayback(for entry: CachedVideoEntry) {
        activeSession = makeLocalSession(
            detail: entry.asItemDetail(),
            fileURL: entry.fileURL,
            sourceSignature: entry.sourceSignature
        )
        errorMessage = nil
    }

    func closePlayer() {
        activePlaybackRequestID = nil
        activePlaybackRequestItemID = nil
        isPreparingPlayback = false
        cancelReconnectTask()
        initialPlaybackTask?.cancel()
        initialPlaybackTask = nil
        activeSession?.stopPlayback()
        activeSession = nil
    }

    func playerViewDidDisappear(for session: PlayerSession) {
        if activeSession?.id == session.id {
            cancelReconnectTask()
            initialPlaybackTask?.cancel()
            initialPlaybackTask = nil
            activeSession = nil
        }
    }

    func savePlaybackPosition(for itemID: String, seconds: Double, duration: Double?) {
        guard seconds.isFinite else { return }
        let clampedSeconds = max(0, seconds)

        if let duration, duration.isFinite, duration > 0 {
            let finishedThreshold = max(duration - 15, duration * 0.95)
            if clampedSeconds >= finishedThreshold {
                playbackPositionStore.setPosition(nil, for: itemID)
                return
            }
        }

        guard clampedSeconds >= 5 else {
            playbackPositionStore.setPosition(nil, for: itemID)
            return
        }

        playbackPositionStore.setPosition(clampedSeconds, for: itemID)
    }

    func clearPlaybackPosition(for itemID: String) {
        playbackPositionStore.setPosition(nil, for: itemID)
    }

    func handlePlaybackInterruption(for session: PlayerSession, at seconds: Double) {
        guard session.isRemote else { return }
        if switchToLocalIfAvailable(
            for: session,
            at: seconds,
            message: "Connection to the Pi dropped. Continuing from the cached copy on this iPhone."
        ) {
            return
        }

        beginReconnect(
            for: session,
            at: seconds,
            message: "Connection to the Pi dropped. Reconnecting to continue playback."
        )
    }

    func handlePlaybackFailure(for session: PlayerSession, message: String, at seconds: Double) {
        guard session.isRemote else {
            errorMessage = message
            return
        }
        if switchToLocalIfAvailable(
            for: session,
            at: seconds,
            message: "Remote playback failed. Continuing from the cached copy on this iPhone."
        ) {
            return
        }

        beginReconnect(for: session, at: seconds, message: message)
    }

    func maybeStartCaching(for session: PlayerSession, at seconds: Double) {
        guard session.isRemote else { return }
        guard isAppForeground else { return }

        if let cachedURL = cacheStore.cachedFileURL(itemID: session.detail.itemID, sourceSignature: session.sourceSignature) {
            session.noteCachedFile(cachedURL)
            session.cacheDownloadStarted = true
            refreshOfflineLibrary()
            return
        }

        let taskKey = cacheTaskKey(itemID: session.detail.itemID, sourceSignature: session.sourceSignature)
        if cacheTasks[taskKey] != nil {
            session.cacheDownloadStarted = true
            return
        }

        guard !session.cacheDownloadStarted else { return }
        guard seconds >= 20 else { return }
        session.cacheDownloadStarted = true
        startCachingRemoteAsset(detail: session.detail, sourceSignature: session.sourceSignature)
    }

    private func makeRemoteSession(
        detail: ItemDetailResponse,
        playlistURL: URL,
        sourceSignature: String
    ) -> PlayerSession {
        PlayerSession(
            detail: detail,
            sourceSignature: sourceSignature,
            playbackURL: playlistURL,
            playbackSource: .remote,
            resumePositionSeconds: resumePosition(for: detail.itemID),
            remotePlaylistURL: playlistURL,
            localFileURL: nil,
            playbackState: .loading
        )
    }

    private func makeLocalSession(detail: ItemDetailResponse, fileURL: URL, sourceSignature: String) -> PlayerSession {
        cacheStore.markAccess(itemID: detail.itemID, sourceSignature: sourceSignature)
        return PlayerSession(
            detail: detail,
            sourceSignature: sourceSignature,
            playbackURL: fileURL,
            playbackSource: .local,
            resumePositionSeconds: resumePosition(for: detail.itemID),
            remotePlaylistURL: nil,
            localFileURL: fileURL,
            playbackState: .ready
        )
    }

    private func makeLoadingSession(for node: LibraryNode) -> PlayerSession {
        PlayerSession(
            detail: provisionalDetail(for: node),
            sourceSignature: "pending:\(node.itemID)",
            playbackSource: .remote,
            resumePositionSeconds: resumePosition(for: node.itemID),
            remotePlaylistURL: nil,
            localFileURL: nil,
            playbackState: .loading
        )
    }

    private func switchToLocalIfAvailable(for session: PlayerSession, at seconds: Double, message: String) -> Bool {
        guard let localFileURL = cacheStore.cachedFileURL(itemID: session.detail.itemID, sourceSignature: session.sourceSignature) else {
            savePlaybackPosition(for: session.detail.itemID, seconds: seconds, duration: session.detail.metadata.durationSeconds)
            return false
        }

        cancelReconnectTask()
        session.switchToLocal(fileURL: localFileURL, resumePositionSeconds: seconds)
        errorMessage = message
        refreshOfflineLibrary()
        return true
    }

    private func beginReconnect(for session: PlayerSession, at seconds: Double, message: String) {
        savePlaybackPosition(for: session.detail.itemID, seconds: seconds, duration: session.detail.metadata.durationSeconds)
        guard reconnectTask == nil else { return }

        errorMessage = message
        session.playbackState = .reconnecting
        reconnectTask = Task { [weak self] in
            guard let self else { return }
            var delaySeconds = 1.0

            while !Task.isCancelled {
                let state = await MainActor.run { () -> (shouldContinue: Bool, baseURL: URL?, resume: Double) in
                    guard self.activeSession?.id == session.id, session.isRemote else {
                        return (false, nil, 0)
                    }
                    let resume = self.resumePosition(for: session.detail.itemID) ?? max(0, seconds)
                    return (true, self.workerBaseURL(), resume)
                }

                guard state.shouldContinue else {
                    await MainActor.run {
                        self.reconnectTask = nil
                    }
                    return
                }

                if let cachedURL = await MainActor.run(body: {
                    self.cacheStore.cachedFileURL(itemID: session.detail.itemID, sourceSignature: session.sourceSignature)
                }) {
                    await MainActor.run {
                        session.switchToLocal(fileURL: cachedURL, resumePositionSeconds: state.resume)
                        self.errorMessage = "Connection to the Pi dropped. Continuing from the cached copy on this iPhone."
                        self.reconnectTask = nil
                        self.refreshOfflineLibrary()
                    }
                    return
                }

                guard let baseURL = state.baseURL else {
                    await MainActor.run {
                        self.errorMessage = "Reconnecting to the Pi..."
                    }
                    try? await Task.sleep(for: .seconds(delaySeconds))
                    delaySeconds = min(delaySeconds * 2, 15)
                    continue
                }

                let client = await MainActor.run {
                    self.workerClientFactory(baseURL)
                }

                do {
                    let playbackSession = try await client.createPlaybackSession(itemID: session.detail.itemID)
                    guard let playlistURL = URL(string: playbackSession.playlistURL) else {
                        throw URLError(.badURL)
                    }

                    await MainActor.run {
                        guard self.activeSession?.id == session.id else {
                            self.reconnectTask = nil
                            return
                        }
                        session.switchToRemote(playbackURL: playlistURL, resumePositionSeconds: state.resume)
                        session.playbackState = .loading
                        self.errorMessage = nil
                        self.reconnectTask = nil
                    }
                    return
                } catch is CancellationError {
                    break
                } catch {
                    await MainActor.run {
                        self.savePlaybackPosition(
                            for: session.detail.itemID,
                            seconds: state.resume,
                            duration: session.detail.metadata.durationSeconds
                        )
                        session.playbackState = .reconnecting
                        self.errorMessage = "Reconnecting to the Pi..."
                    }
                    try? await Task.sleep(for: .seconds(delaySeconds))
                    delaySeconds = min(delaySeconds * 2, 15)
                }
            }

            await MainActor.run {
                self.reconnectTask = nil
            }
        }
    }

    private func startCachingRemoteAsset(detail: ItemDetailResponse, sourceSignature: String) {
        let taskKey = cacheTaskKey(itemID: detail.itemID, sourceSignature: sourceSignature)
        if let cachedURL = cacheStore.cachedFileURL(itemID: detail.itemID, sourceSignature: sourceSignature) {
            activeSession?.noteCachedFile(cachedURL)
            refreshOfflineLibrary()
            return
        }
        guard cacheTasks[taskKey] == nil else { return }

        cacheTasks[taskKey] = Task(priority: .background) { [weak self] in
            guard let self else { return }
            defer {
                Task { @MainActor in
                    self.cacheTasks.removeValue(forKey: taskKey)
                    if
                        let activeSession = self.activeSession,
                        activeSession.detail.itemID == detail.itemID,
                        self.cacheStore.cachedFileURL(itemID: detail.itemID, sourceSignature: sourceSignature) == nil
                    {
                        activeSession.cacheDownloadStarted = false
                    }
                }
            }

            do {
                guard let baseURL = await MainActor.run(body: { self.workerBaseURL() }) else {
                    throw URLError(.cannotFindHost)
                }
                let client = await MainActor.run {
                    self.workerClientFactory(baseURL)
                }

                var asset = try await client.createVodAsset(itemID: detail.itemID)
                if !asset.ready {
                    asset = try await Self.pollUntilVodReady(client: client, assetID: asset.assetID)
                }

                try Task.checkCancellation()
                guard let remoteURL = URL(string: asset.streamURL) else {
                    throw URLError(.badURL)
                }

                var request = URLRequest(url: remoteURL)
                request.timeoutInterval = 60 * 60
                let (bytes, response) = try await URLSession.shared.bytes(for: request)
                guard let http = response as? HTTPURLResponse, (200 ... 299).contains(http.statusCode) else {
                    throw URLError(.badServerResponse)
                }

                let localURL = try await MainActor.run {
                    try self.cacheStore.startPartialDownload(
                        detail: detail,
                        sourceSignature: asset.sourceSignature
                    )
                }

                let handle = try FileHandle(forWritingTo: localURL)
                defer {
                    try? handle.close()
                }

                var buffer = Data()
                var writtenBytes: Int64 = 0
                var nextProgressFlush: Int64 = 512 * 1024

                for try await byte in bytes {
                    try Task.checkCancellation()
                    buffer.append(byte)
                    if buffer.count >= 64 * 1024 {
                        try handle.write(contentsOf: buffer)
                        writtenBytes += Int64(buffer.count)
                        buffer.removeAll(keepingCapacity: true)

                        if writtenBytes >= nextProgressFlush {
                            let progressBytes = writtenBytes
                            await MainActor.run {
                                self.cacheStore.updatePartialDownload(
                                    itemID: detail.itemID,
                                    sourceSignature: asset.sourceSignature,
                                    byteSize: progressBytes
                                )
                            }
                            nextProgressFlush += 512 * 1024
                        }
                    }
                }

                if !buffer.isEmpty {
                    try handle.write(contentsOf: buffer)
                    writtenBytes += Int64(buffer.count)
                }

                try await MainActor.run {
                    self.cacheStore.updatePartialDownload(
                        itemID: detail.itemID,
                        sourceSignature: asset.sourceSignature,
                        byteSize: writtenBytes
                    )
                    let finalURL = try self.cacheStore.finalizePartialDownload(
                        itemID: detail.itemID,
                        sourceSignature: asset.sourceSignature
                    )
                    if let activeSession = self.activeSession, activeSession.detail.itemID == detail.itemID {
                        activeSession.noteCachedFile(finalURL)
                    }
                    self.refreshOfflineLibrary()
                }
            } catch is CancellationError {
                return
            } catch {
                return
            }
        }
    }

    private static func pollUntilVodReady(client: any WorkerServing, assetID: String) async throws -> VodAssetResponse {
        for _ in 0 ..< 120 {
            try Task.checkCancellation()
            let status = try await client.fetchVodAssetStatus(assetID: assetID)
            if status.ready {
                return status
            }
            if let error = status.error, !error.isEmpty {
                throw NSError(domain: "WorkerClient", code: 500, userInfo: [NSLocalizedDescriptionKey: error])
            }
            try await Task.sleep(for: .seconds(1))
        }

        throw NSError(
            domain: "WorkerClient",
            code: 504,
            userInfo: [NSLocalizedDescriptionKey: "Timed out preparing the video for background caching."]
        )
    }

    private func cacheTaskKey(itemID: String, sourceSignature: String) -> String {
        "\(itemID)|\(sourceSignature)"
    }

    private func cancelCacheTasks() {
        for task in cacheTasks.values {
            task.cancel()
        }
        cacheTasks.removeAll()
        if
            let activeSession,
            activeSession.isRemote,
            cacheStore.cachedFileURL(itemID: activeSession.detail.itemID, sourceSignature: activeSession.sourceSignature) == nil
        {
            activeSession.cacheDownloadStarted = false
        }
    }

    private func cancelReconnectTask() {
        reconnectTask?.cancel()
        reconnectTask = nil
    }

    private func beginInitialPlaybackAttach(for session: PlayerSession, baseURL: URL, startingMessage: String) {
        initialPlaybackTask?.cancel()
        initialPlaybackTask = Task { [weak self] in
            guard let self else { return }
            let client = await MainActor.run { self.workerClientFactory(baseURL) }
            var delaySeconds = 1.0

            while !Task.isCancelled {
                do {
                    let playbackSession = try await client.createPlaybackSession(itemID: session.detail.itemID)
                    guard let playlistURL = URL(string: playbackSession.playlistURL) else {
                        throw URLError(.badURL)
                    }

                    await MainActor.run {
                        guard self.activeSession?.id == session.id else {
                            self.initialPlaybackTask = nil
                            return
                        }
                        session.switchToRemote(playbackURL: playlistURL, resumePositionSeconds: session.effectiveSeekTargetSeconds)
                        self.playbackPreparationMessage = startingMessage
                        self.errorMessage = nil
                        self.initialPlaybackTask = nil
                    }
                    return
                } catch is CancellationError {
                    break
                } catch {
                    await MainActor.run {
                        guard self.activeSession?.id == session.id else {
                            self.initialPlaybackTask = nil
                            return
                        }
                        session.playbackState = .loading
                        self.playbackPreparationMessage = "Retrying stream"
                    }
                    try? await Task.sleep(for: .seconds(delaySeconds))
                    delaySeconds = min(delaySeconds * 2, 15)
                }
            }

            await MainActor.run {
                self.initialPlaybackTask = nil
            }
        }
    }

    private func provisionalDetail(for node: LibraryNode) -> ItemDetailResponse {
        ItemDetailResponse(
            itemID: node.itemID,
            title: node.displayName,
            relativePath: node.relativePath,
            fileName: (node.relativePath as NSString).lastPathComponent,
            sourceSignature: "pending:\(node.itemID)",
            metadata: MediaMetadata(
                container: nil,
                durationSeconds: nil,
                width: nil,
                height: nil,
                resolution: nil,
                audioStreams: [],
                sizeBytes: nil
            )
        )
    }

    private func candidateHosts() -> [String] {
        var hosts: [String] = []
        let trimmed = manualWorkerHost.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            hosts.append(trimmed)
        }
        hosts.append(contentsOf: [
            "192.168.77.1",
            "kinopub-pi.local",
            "raspberrypi1.local",
            "raspberrypi.local",
        ])
        var unique: [String] = []
        for host in hosts where !unique.contains(host) {
            unique.append(host)
        }
        return unique
    }

    private func probeLoop() async {
        while !Task.isCancelled {
            if activeConnectionMode != "Manual Fallback", let discovered = await findReachableHost() {
                let shouldReplace = workerHost != discovered || activeConnectionMode != "Hotspot Fallback"
                if shouldReplace {
                    workerHost = discovered
                    activeConnectionMode = "Hotspot Fallback"
                    connectionHeadline = "Worker reachable on hotspot IP"
                    connectionDetail = "Connected to \(discovered):8877 using the hotspot fallback path."
                    await loadLibrary()
                }
            }
            try? await Task.sleep(for: .seconds(3))
        }
    }

    private func findReachableHost() async -> String? {
        for host in candidateHosts() {
            guard let encodedHost = host.addingPercentEncoding(withAllowedCharacters: .urlHostAllowed) else {
                continue
            }
            guard let url = URL(string: "http://\(encodedHost):8877/health") else {
                continue
            }
            var request = URLRequest(url: url)
            request.timeoutInterval = 1.2
            do {
                let (_, response) = try await URLSession.shared.data(for: request)
                if let http = response as? HTTPURLResponse, http.statusCode == 200 {
                    return host
                }
            } catch {
                continue
            }
        }
        return nil
    }

    private func resumePosition(for itemID: String) -> Double? {
        guard let position = playbackPositionStore.position(for: itemID), position >= 5 else {
            return nil
        }
        return position
    }
}

struct CachedVideoEntry: Codable, Hashable, Identifiable {
    let itemID: String
    let sourceSignature: String
    let localFilePath: String
    let createdAt: Double
    var lastAccessedAt: Double
    var expiresAt: Double
    var byteSize: Int64
    var isComplete: Bool
    let title: String
    let relativePath: String
    let fileName: String
    let durationSeconds: Double?

    var id: String {
        "\(itemID)|\(sourceSignature)"
    }

    var fileURL: URL {
        URL(fileURLWithPath: localFilePath)
    }

    func asItemDetail() -> ItemDetailResponse {
        ItemDetailResponse(
            itemID: itemID,
            title: title,
            relativePath: relativePath,
            fileName: fileName,
            sourceSignature: sourceSignature,
            metadata: MediaMetadata(
                container: "mp4",
                durationSeconds: durationSeconds,
                width: nil,
                height: nil,
                resolution: nil,
                audioStreams: [],
                sizeBytes: Int(byteSize)
            )
        )
    }
}

final class VideoCacheStore: VideoCacheStoring {
    private let fileManager = FileManager.default
    private let ttlSeconds: Double = 5 * 24 * 60 * 60
    private let rootDirectory: URL
    private let manifestURL: URL
    private var entries: [String: CachedVideoEntry]

    init() {
        let cachesDirectory = fileManager.urls(for: .cachesDirectory, in: .userDomainMask).first!
        rootDirectory = cachesDirectory.appendingPathComponent("KinopubVideoCache", isDirectory: true)
        manifestURL = rootDirectory.appendingPathComponent("manifest.json")
        try? fileManager.createDirectory(at: rootDirectory, withIntermediateDirectories: true)
        if
            let data = try? Data(contentsOf: manifestURL),
            let decoded = try? JSONDecoder().decode([String: CachedVideoEntry].self, from: data)
        {
            entries = decoded
        } else {
            entries = [:]
        }
        cleanupExpired()
    }

    func cachedFileURL(itemID: String, sourceSignature: String) -> URL? {
        cleanupExpired()
        let key = cacheKey(itemID: itemID, sourceSignature: sourceSignature)
        guard var entry = entries[key], fileManager.fileExists(atPath: entry.localFilePath) else {
            removeEntry(key)
            return nil
        }
        guard entry.isComplete else {
            return nil
        }
        let now = Date().timeIntervalSince1970
        entry.lastAccessedAt = now
        entry.expiresAt = now + ttlSeconds
        entries[key] = entry
        saveManifest()
        return entry.fileURL
    }

    func latestEntry(for itemID: String) -> CachedVideoEntry? {
        cleanupExpired()
        return entries.values
            .filter { $0.itemID == itemID && fileManager.fileExists(atPath: $0.localFilePath) }
            .sorted { $0.lastAccessedAt > $1.lastAccessedAt }
            .first
    }

    func markAccess(itemID: String, sourceSignature: String) {
        _ = cachedFileURL(itemID: itemID, sourceSignature: sourceSignature)
    }

    func startPartialDownload(detail: ItemDetailResponse, sourceSignature: String) throws -> URL {
        cleanupExpired()
        let key = cacheKey(itemID: detail.itemID, sourceSignature: sourceSignature)
        let fileURL = rootDirectory.appendingPathComponent(fileName(itemID: detail.itemID, sourceSignature: sourceSignature))
        if fileManager.fileExists(atPath: fileURL.path) {
            try fileManager.removeItem(at: fileURL)
        }
        _ = fileManager.createFile(atPath: fileURL.path, contents: nil)

        let now = Date().timeIntervalSince1970
        entries[key] = CachedVideoEntry(
            itemID: detail.itemID,
            sourceSignature: sourceSignature,
            localFilePath: fileURL.path,
            createdAt: now,
            lastAccessedAt: now,
            expiresAt: now + ttlSeconds,
            byteSize: 0,
            isComplete: false,
            title: detail.title,
            relativePath: detail.relativePath,
            fileName: detail.fileName,
            durationSeconds: detail.metadata.durationSeconds
        )
        saveManifest()
        return fileURL
    }

    func updatePartialDownload(itemID: String, sourceSignature: String, byteSize: Int64) {
        let key = cacheKey(itemID: itemID, sourceSignature: sourceSignature)
        guard var entry = entries[key] else { return }
        let now = Date().timeIntervalSince1970
        entry.byteSize = byteSize
        entry.lastAccessedAt = now
        entry.expiresAt = now + ttlSeconds
        entries[key] = entry
        saveManifest()
    }

    func finalizePartialDownload(itemID: String, sourceSignature: String) throws -> URL {
        let key = cacheKey(itemID: itemID, sourceSignature: sourceSignature)
        guard var entry = entries[key] else {
            throw URLError(.fileDoesNotExist)
        }
        let fileURL = URL(fileURLWithPath: entry.localFilePath)
        let size = (try? fileURL.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
        let now = Date().timeIntervalSince1970
        entry.byteSize = Int64(size)
        entry.isComplete = true
        entry.lastAccessedAt = now
        entry.expiresAt = now + ttlSeconds
        entries[key] = entry
        saveManifest()
        return fileURL
    }

    func completeEntries() -> [CachedVideoEntry] {
        cleanupExpired()
        return entries.values
            .filter { $0.isComplete && fileManager.fileExists(atPath: $0.localFilePath) }
    }

    func cleanupExpired() {
        let now = Date().timeIntervalSince1970
        let expiredKeys = entries
            .filter { _, entry in
                entry.expiresAt <= now || !fileManager.fileExists(atPath: entry.localFilePath)
            }
            .map(\.key)

        for key in expiredKeys {
            removeEntry(key)
        }
        if !expiredKeys.isEmpty {
            saveManifest()
        }
    }

    private func removeEntry(_ key: String) {
        guard let entry = entries.removeValue(forKey: key) else { return }
        if fileManager.fileExists(atPath: entry.localFilePath) {
            try? fileManager.removeItem(atPath: entry.localFilePath)
        }
    }

    private func saveManifest() {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let data = try? encoder.encode(entries) {
            try? data.write(to: manifestURL, options: .atomic)
        }
    }

    private func cacheKey(itemID: String, sourceSignature: String) -> String {
        "\(itemID)|\(sourceSignature)"
    }

    private func fileName(itemID: String, sourceSignature: String) -> String {
        let safeItemID = itemID.replacingOccurrences(of: ":", with: "_")
        let safeSignature = sourceSignature.replacingOccurrences(of: ":", with: "_")
        return "\(safeItemID)_\(safeSignature).mp4"
    }
}
