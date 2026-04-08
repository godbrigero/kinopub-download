import Foundation

@MainActor
final class AppModel: ObservableObject {
    @Published var connectionHeadline = "Starting discovery"
    @Published var connectionDetail = "Join the Kinopub Pi hotspot and the app will find the worker automatically."
    @Published var workerHost: String?
    @Published var manualWorkerHost = UserDefaults.standard.string(forKey: "manualWorkerHost") ?? ""
    @Published var activeConnectionMode: String = "Bonjour Discovery"
    @Published var libraryRoot: LibraryNode?
    @Published var isLoadingLibrary = false
    @Published var isPreparingPlayback = false
    @Published var playbackPreparationMessage = "Preparing video"
    @Published var activeSession: PlayerSession?
    @Published var errorMessage: String?

    private let controlServer = ControlServer()
    private let cacheStore = VideoCacheStore()
    private var started = false
    private var probeTask: Task<Void, Never>?
    private var cacheTasks: [String: Task<Void, Never>] = [:]
    private let playbackPositionsKey = "playbackPositions"

    func startIfNeeded() {
        guard !started else { return }
        started = true
        cacheStore.cleanupExpired()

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
            let response = try await WorkerClient(baseURL: baseURL).fetchLibraryTree()
            libraryRoot = response.root
            errorMessage = nil
        } catch {
            libraryRoot = nil
            errorMessage = error.localizedDescription
        }
    }

    func preparePlayback(for node: LibraryNode) async {
        isPreparingPlayback = true
        defer { isPreparingPlayback = false }
        playbackPreparationMessage = "Preparing video"

        do {
            guard let baseURL = workerBaseURL() else {
                throw NSError(domain: "AppModel", code: 1, userInfo: [NSLocalizedDescriptionKey: "The Pi worker is not connected."])
            }

            let client = WorkerClient(baseURL: baseURL)
            let detail = try await client.fetchItemDetail(itemID: node.itemID)

            if let localFileURL = cacheStore.cachedFileURL(itemID: detail.itemID, sourceSignature: detail.sourceSignature) {
                activeSession = makeLocalSession(detail: detail, fileURL: localFileURL, sourceSignature: detail.sourceSignature)
                errorMessage = nil
                return
            }

            playbackPreparationMessage = "Preparing full video on the Pi"
            var asset = try await client.createVodAsset(itemID: node.itemID)
            if !asset.ready {
                asset = try await pollUntilVodReady(client: client, assetID: asset.assetID)
            }

            guard let remoteURL = URL(string: asset.streamURL) else {
                throw URLError(.badURL)
            }

            playbackPreparationMessage = "Downloading full video to this iPhone"
            let localFileURL = try await downloadRemoteAssetToCache(
                detail: detail,
                sourceSignature: asset.sourceSignature,
                remoteURL: remoteURL
            )
            activeSession = makeLocalSession(
                detail: detail,
                fileURL: localFileURL,
                sourceSignature: asset.sourceSignature
            )
            errorMessage = nil
        } catch {
            if let cached = cacheStore.latestEntry(for: node.itemID) {
                activeSession = makeLocalSession(detail: cached.asItemDetail(), fileURL: cached.fileURL, sourceSignature: cached.sourceSignature)
                errorMessage = nil
                return
            }
            errorMessage = error.localizedDescription
        }
    }

    func closePlayer() {
        activeSession?.player.pause()
        activeSession = nil
    }

    func savePlaybackPosition(for itemID: String, seconds: Double, duration: Double?) {
        guard seconds.isFinite else { return }
        var positions = playbackPositions()
        let clampedSeconds = max(0, seconds)

        if let duration, duration.isFinite, duration > 0 {
            let finishedThreshold = max(duration - 15, duration * 0.95)
            if clampedSeconds >= finishedThreshold {
                positions.removeValue(forKey: itemID)
                UserDefaults.standard.set(positions, forKey: playbackPositionsKey)
                return
            }
        }

        guard clampedSeconds >= 5 else {
            positions.removeValue(forKey: itemID)
            UserDefaults.standard.set(positions, forKey: playbackPositionsKey)
            return
        }

        positions[itemID] = clampedSeconds
        UserDefaults.standard.set(positions, forKey: playbackPositionsKey)
    }

    func clearPlaybackPosition(for itemID: String) {
        var positions = playbackPositions()
        positions.removeValue(forKey: itemID)
        UserDefaults.standard.set(positions, forKey: playbackPositionsKey)
    }

    func handlePlaybackInterruption(for session: PlayerSession, at seconds: Double) {
        guard session.isRemote else { return }
        if let localFileURL = cacheStore.fallbackFileURL(itemID: session.detail.itemID, sourceSignature: session.sourceSignature) {
            session.switchToLocal(fileURL: localFileURL, resumePositionSeconds: seconds)
            errorMessage = "Connection to the Pi dropped. Continuing from the cached copy on this iPhone."
            return
        }

        savePlaybackPosition(for: session.detail.itemID, seconds: seconds, duration: session.detail.metadata.durationSeconds)
        errorMessage = "Connection to the Pi dropped before a full cached copy was available."
    }

    func handlePlaybackFailure(for session: PlayerSession, message: String, at seconds: Double) {
        guard session.isRemote else {
            errorMessage = message
            return
        }
        if let localFileURL = cacheStore.fallbackFileURL(itemID: session.detail.itemID, sourceSignature: session.sourceSignature) {
            session.switchToLocal(fileURL: localFileURL, resumePositionSeconds: seconds)
            errorMessage = "Remote playback failed. Continuing from the cached copy on this iPhone."
            return
        }

        savePlaybackPosition(for: session.detail.itemID, seconds: seconds, duration: session.detail.metadata.durationSeconds)
        errorMessage = message
    }

    func maybeStartCaching(for session: PlayerSession, at seconds: Double) {
        guard session.isRemote else { return }
        guard !session.cacheDownloadStarted else { return }
        guard seconds >= 20 else { return }
        guard let remoteURL = session.remoteStreamURL else { return }
        session.cacheDownloadStarted = true
        startCachingRemoteAsset(detail: session.detail, sourceSignature: session.sourceSignature, remoteURL: remoteURL)
    }

    private func makeLocalSession(detail: ItemDetailResponse, fileURL: URL, sourceSignature: String) -> PlayerSession {
        cacheStore.markAccess(itemID: detail.itemID, sourceSignature: sourceSignature)
        return PlayerSession(
            detail: detail,
            sourceSignature: sourceSignature,
            playbackURL: fileURL,
            playbackSource: .local,
            resumePositionSeconds: resumePosition(for: detail.itemID),
            remoteStreamURL: nil,
            localFileURL: fileURL
        )
    }

    private func downloadRemoteAssetToCache(
        detail: ItemDetailResponse,
        sourceSignature: String,
        remoteURL: URL
    ) async throws -> URL {
        if let cachedURL = cacheStore.cachedFileURL(itemID: detail.itemID, sourceSignature: sourceSignature) {
            return cachedURL
        }

        var request = URLRequest(url: remoteURL)
        request.timeoutInterval = 60 * 60
        let (bytes, response) = try await URLSession.shared.bytes(for: request)
        guard let http = response as? HTTPURLResponse, (200 ... 299).contains(http.statusCode) else {
            throw URLError(.badServerResponse)
        }

        let localURL = try cacheStore.startPartialDownload(
            detail: detail,
            sourceSignature: sourceSignature
        )

        let handle = try FileHandle(forWritingTo: localURL)
        do {
            var buffer = Data()
            var writtenBytes: Int64 = 0
            var nextProgressFlush: Int64 = 512 * 1024

            for try await byte in bytes {
                buffer.append(byte)
                if buffer.count >= 64 * 1024 {
                    try handle.write(contentsOf: buffer)
                    writtenBytes += Int64(buffer.count)
                    buffer.removeAll(keepingCapacity: true)

                    if writtenBytes >= nextProgressFlush {
                        cacheStore.updatePartialDownload(
                            itemID: detail.itemID,
                            sourceSignature: sourceSignature,
                            byteSize: writtenBytes
                        )
                        nextProgressFlush += 512 * 1024
                    }
                }
            }

            if !buffer.isEmpty {
                try handle.write(contentsOf: buffer)
                writtenBytes += Int64(buffer.count)
            }

            cacheStore.updatePartialDownload(
                itemID: detail.itemID,
                sourceSignature: sourceSignature,
                byteSize: writtenBytes
            )
        } catch {
            try? handle.close()
            throw error
        }

        try handle.close()
        return try cacheStore.finalizePartialDownload(
            itemID: detail.itemID,
            sourceSignature: sourceSignature
        )
    }

    private func startCachingRemoteAsset(detail: ItemDetailResponse, sourceSignature: String, remoteURL: URL) {
        let taskKey = "\(detail.itemID)|\(sourceSignature)"
        if cacheStore.cachedFileURL(itemID: detail.itemID, sourceSignature: sourceSignature) != nil {
            if let activeSession, activeSession.detail.itemID == detail.itemID {
                activeSession.noteCachedFile(cacheStore.cachedFileURL(itemID: detail.itemID, sourceSignature: sourceSignature)!)
            }
            return
        }
        if cacheTasks[taskKey] != nil {
            return
        }

        cacheTasks[taskKey] = Task { [weak self] in
            defer {
                Task { @MainActor in
                    self?.cacheTasks.removeValue(forKey: taskKey)
                }
            }

            do {
                var request = URLRequest(url: remoteURL)
                request.timeoutInterval = 60 * 60
                let (bytes, response) = try await URLSession.shared.bytes(for: request)
                guard let http = response as? HTTPURLResponse, (200 ... 299).contains(http.statusCode) else {
                    throw URLError(.badServerResponse)
                }

                let localURL = try await MainActor.run {
                    guard let self else { throw URLError(.unknown) }
                    return try self.cacheStore.startPartialDownload(
                        detail: detail,
                        sourceSignature: sourceSignature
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
                    buffer.append(byte)
                    if buffer.count >= 64 * 1024 {
                        try handle.write(contentsOf: buffer)
                        writtenBytes += Int64(buffer.count)
                        buffer.removeAll(keepingCapacity: true)

                        if writtenBytes >= nextProgressFlush {
                            let progressBytes = writtenBytes
                            await MainActor.run {
                                self?.cacheStore.updatePartialDownload(
                                    itemID: detail.itemID,
                                    sourceSignature: sourceSignature,
                                    byteSize: progressBytes
                                )
                            }
                            nextProgressFlush += 512 * 1024
                        }
                    }
                }

                if !buffer.isEmpty {
                    try handle.write(contentsOf: buffer)
                }

                try await MainActor.run {
                    guard let self else { throw URLError(.unknown) }
                    let finalURL = try self.cacheStore.finalizePartialDownload(
                        itemID: detail.itemID,
                        sourceSignature: sourceSignature
                    )
                    if let activeSession = self.activeSession, activeSession.detail.itemID == detail.itemID {
                        activeSession.noteCachedFile(finalURL)
                    }
                }
            } catch {
                // Leave remote playback alone; if the connection drops later, the player will fall back only if a cached file exists.
            }
        }
    }

    private func pollUntilVodReady(client: WorkerClient, assetID: String) async throws -> VodAssetResponse {
        for _ in 0 ..< 120 {
            let status = try await client.fetchVodAssetStatus(assetID: assetID)
            if status.ready {
                return status
            }
            if let error = status.error, !error.isEmpty {
                throw NSError(domain: "WorkerClient", code: 500, userInfo: [NSLocalizedDescriptionKey: error])
            }
            try await Task.sleep(for: .seconds(1))
        }

        throw NSError(domain: "WorkerClient", code: 504, userInfo: [NSLocalizedDescriptionKey: "Timed out preparing the video for playback."])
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

    private func playbackPositions() -> [String: Double] {
        guard let raw = UserDefaults.standard.dictionary(forKey: playbackPositionsKey) else {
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

    private func resumePosition(for itemID: String) -> Double? {
        let position = playbackPositions()[itemID]
        guard let position, position >= 5 else { return nil }
        return position
    }
}

private struct CachedVideoEntry: Codable {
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

private final class VideoCacheStore {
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

    func fallbackFileURL(itemID: String, sourceSignature: String) -> URL? {
        cleanupExpired()
        let key = cacheKey(itemID: itemID, sourceSignature: sourceSignature)
        guard var entry = entries[key], fileManager.fileExists(atPath: entry.localFilePath) else {
            removeEntry(key)
            return nil
        }
        let fileSize = (try? URL(fileURLWithPath: entry.localFilePath).resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
        guard fileSize > 256 * 1024 else {
            return nil
        }
        let now = Date().timeIntervalSince1970
        entry.lastAccessedAt = now
        entry.expiresAt = now + ttlSeconds
        entry.byteSize = Int64(fileSize)
        entries[key] = entry
        saveManifest()
        return entry.fileURL
    }

    func latestEntry(for itemID: String) -> CachedVideoEntry? {
        cleanupExpired()
        let matching = entries.values
            .filter { $0.itemID == itemID && fileManager.fileExists(atPath: $0.localFilePath) }
            .sorted { $0.lastAccessedAt > $1.lastAccessedAt }
        guard let entry = matching.first else { return nil }
        return entry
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
        fileManager.createFile(atPath: fileURL.path, contents: nil)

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

    func cleanupExpired() {
        let now = Date().timeIntervalSince1970
        let expiredKeys = entries
            .filter { key, entry in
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
