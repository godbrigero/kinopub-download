import Foundation
import XCTest
@testable import KinopubPhonePlayer

@MainActor
final class AppModelPlaybackTests: XCTestCase {
    private let clock = ContinuousClock()

    func testPreparePlaybackStartsRemoteSessionWithoutBlockingOnVod() async throws {
        let worker = MockWorkerClient()
        worker.itemDetail = fixtureDetail()
        worker.playbackSessionResults = [.success(fixturePlaybackSession(url: "http://127.0.0.1:8877/sessions/abc/master.m3u8"))]
        let positions = MockPlaybackPositionStore(values: ["video:test": 84])
        let model = AppModel(
            controlServer: MockControlServer(),
            cacheStore: MockCacheStore(),
            playbackPositionStore: positions,
            workerClientFactory: { _ in worker }
        )
        model.workerHost = "127.0.0.1"

        await model.preparePlayback(for: fixtureNode())

        XCTAssertEqual(worker.createPlaybackSessionCallCount, 1)
        XCTAssertEqual(worker.createVodAssetCallCount, 0)
        XCTAssertEqual(model.activeSession?.playbackSource, .remote)
        XCTAssertEqual(model.activeSession?.resumePositionSeconds, 84)
        XCTAssertEqual(model.activeSession?.remotePlaylistURL?.absoluteString, "http://127.0.0.1:8877/sessions/abc/master.m3u8")
    }

    func testPlaybackTimelineUsesExpectedDurationForStreamingSession() {
        let duration = PlaybackTimeline.displayDuration(expectedDuration: 3_600, currentSeconds: 42)

        XCTAssertEqual(duration, 3_600)
        XCTAssertEqual(PlaybackTimeline.displayCurrentTime(42, duration: duration), 42)
        XCTAssertEqual(PlaybackTimeline.progress(currentSeconds: 1_800, duration: duration), 0.5, accuracy: 0.0001)
    }

    func testPlaybackTimelineClampsCurrentTimeToExpectedDuration() {
        let duration = PlaybackTimeline.displayDuration(expectedDuration: 120, currentSeconds: 10)

        XCTAssertEqual(PlaybackTimeline.displayCurrentTime(240, duration: duration), 120)
    }

    func testPlaybackTimelineFormatsElapsedTime() {
        XCTAssertEqual(PlaybackTimeline.format(seconds: 0), "0:00")
        XCTAssertEqual(PlaybackTimeline.format(seconds: 1_223), "20:23")
        XCTAssertEqual(PlaybackTimeline.format(seconds: 3_723), "1:02:03")
    }

    func testPlaybackInterruptionFallsBackToCompleteCache() async throws {
        let worker = MockWorkerClient()
        worker.itemDetail = fixtureDetail()
        worker.playbackSessionResults = [.success(fixturePlaybackSession(url: "http://127.0.0.1:8877/sessions/abc/master.m3u8"))]

        let cache = MockCacheStore()
        cache.completeFiles["video:test|123:456"] = try makeTemporaryFile(named: "cached.mp4")

        let model = AppModel(
            controlServer: MockControlServer(),
            cacheStore: cache,
            playbackPositionStore: MockPlaybackPositionStore(),
            workerClientFactory: { _ in worker }
        )
        model.workerHost = "127.0.0.1"

        await model.preparePlayback(for: fixtureNode())
        let session = try XCTUnwrap(model.activeSession)

        model.handlePlaybackInterruption(for: session, at: 120)

        XCTAssertEqual(session.playbackSource, .local)
        XCTAssertEqual(session.localFileURL, cache.completeFiles["video:test|123:456"])
    }

    func testRepeatedPreparePlaybackForSameItemWhilePreparingDoesNotDuplicateSessionRequest() async throws {
        let worker = MockWorkerClient()
        worker.itemDetail = fixtureDetail()
        worker.fetchItemDetailDelay = .milliseconds(200)
        worker.playbackSessionResults = [.success(fixturePlaybackSession(url: "http://127.0.0.1:8877/sessions/abc/master.m3u8"))]

        let model = AppModel(
            controlServer: MockControlServer(),
            cacheStore: MockCacheStore(),
            playbackPositionStore: MockPlaybackPositionStore(),
            workerClientFactory: { _ in worker }
        )
        model.workerHost = "127.0.0.1"

        let firstTap = Task { await model.preparePlayback(for: fixtureNode()) }
        await Task.yield()
        let secondTap = Task { await model.preparePlayback(for: fixtureNode()) }

        await firstTap.value
        await secondTap.value

        XCTAssertEqual(worker.fetchItemDetailCallCount, 1)
        XCTAssertEqual(worker.createPlaybackSessionCallCount, 1)
        XCTAssertEqual(model.activeSession?.detail.itemID, "video:test")
    }

    func testPlaybackFailureStartsReconnectAndRestoresRemoteSession() async throws {
        let worker = MockWorkerClient()
        worker.itemDetail = fixtureDetail()
        worker.playbackSessionResults = [
            .success(fixturePlaybackSession(url: "http://127.0.0.1:8877/sessions/first/master.m3u8")),
            .failure(MockError.failed),
            .success(fixturePlaybackSession(url: "http://127.0.0.1:8877/sessions/recovered/master.m3u8")),
        ]

        let positions = MockPlaybackPositionStore()
        let model = AppModel(
            controlServer: MockControlServer(),
            cacheStore: MockCacheStore(),
            playbackPositionStore: positions,
            workerClientFactory: { _ in worker }
        )
        model.workerHost = "127.0.0.1"

        await model.preparePlayback(for: fixtureNode())
        let session = try XCTUnwrap(model.activeSession)

        model.handlePlaybackFailure(for: session, message: "Playback failed", at: 33)
        try await Task.sleep(for: .seconds(1.2))

        XCTAssertEqual(worker.createPlaybackSessionCallCount, 3)
        XCTAssertEqual(session.playbackSource, .remote)
        XCTAssertEqual(session.remotePlaylistURL?.absoluteString, "http://127.0.0.1:8877/sessions/recovered/master.m3u8")
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(positions.values["video:test"], 33)
    }

    func testCloseAndReopenSameItemRestoresSavedResumePosition() async throws {
        let worker = MockWorkerClient()
        worker.itemDetail = fixtureDetail()
        worker.playbackSessionResults = [
            .success(fixturePlaybackSession(url: "http://127.0.0.1:8877/sessions/first/master.m3u8")),
            .success(fixturePlaybackSession(url: "http://127.0.0.1:8877/sessions/reopened/master.m3u8")),
        ]

        let positions = MockPlaybackPositionStore()
        let model = AppModel(
            controlServer: MockControlServer(),
            cacheStore: MockCacheStore(),
            playbackPositionStore: positions,
            workerClientFactory: { _ in worker }
        )
        model.workerHost = "127.0.0.1"

        await model.preparePlayback(for: fixtureNode())
        let firstSession = try XCTUnwrap(model.activeSession)
        model.savePlaybackPosition(for: "video:test", seconds: 58, duration: 180)
        model.playerViewDidDisappear(for: firstSession)

        await model.preparePlayback(for: fixtureNode())

        XCTAssertEqual(worker.createPlaybackSessionCallCount, 2)
        XCTAssertEqual(model.activeSession?.resumePositionSeconds, 58)
        XCTAssertEqual(model.activeSession?.remotePlaylistURL?.absoluteString, "http://127.0.0.1:8877/sessions/reopened/master.m3u8")
    }

    func testOfflineLibraryPlaybackUsesCompletedCacheEntry() async throws {
        let cache = MockCacheStore()
        let localURL = try makeTemporaryFile(named: "offline.mp4")
        let entry = CachedVideoEntry(
            itemID: "video:test",
            sourceSignature: "123:456",
            localFilePath: localURL.path,
            createdAt: 1,
            lastAccessedAt: 10,
            expiresAt: 999_999,
            byteSize: 128,
            isComplete: true,
            title: "Movie",
            relativePath: "Movie.mkv",
            fileName: "Movie.mp4",
            durationSeconds: 180
        )
        cache.entries = [entry]

        let model = AppModel(
            controlServer: MockControlServer(),
            cacheStore: cache,
            playbackPositionStore: MockPlaybackPositionStore(values: ["video:test": 42]),
            workerClientFactory: { _ in MockWorkerClient() }
        )

        model.refreshOfflineLibrary()
        XCTAssertEqual(model.offlineEntries.count, 1)

        model.prepareOfflinePlayback(for: entry)

        XCTAssertEqual(model.activeSession?.playbackSource, .local)
        XCTAssertEqual(model.activeSession?.detail.itemID, "video:test")
        XCTAssertEqual(model.activeSession?.resumePositionSeconds, 42)
    }

    func testMaybeStartCachingStartsBackgroundCacheAfterThreshold() async throws {
        let worker = MockWorkerClient()
        worker.itemDetail = fixtureDetail()
        worker.playbackSessionResults = [.success(fixturePlaybackSession(url: "http://127.0.0.1:8877/sessions/abc/master.m3u8"))]
        worker.vodAssetCreateResult = .success(
            VodAssetResponse(
                assetID: "vod:test",
                streamURL: "http://127.0.0.1:9/cache.mp4",
                ready: true,
                cachedOnPi: true,
                sourceSignature: "123:456",
                bytesReady: 1024,
                contentLength: 1024,
                encoder: "copy",
                error: nil
            )
        )
        worker.createVodAssetDelay = .milliseconds(300)

        let model = AppModel(
            controlServer: MockControlServer(),
            cacheStore: MockCacheStore(),
            playbackPositionStore: MockPlaybackPositionStore(),
            workerClientFactory: { _ in worker }
        )
        model.workerHost = "127.0.0.1"

        await model.preparePlayback(for: fixtureNode())
        let session = try XCTUnwrap(model.activeSession)

        model.maybeStartCaching(for: session, at: 10)
        XCTAssertEqual(worker.createVodAssetCallCount, 0)

        model.maybeStartCaching(for: session, at: 25)
        model.maybeStartCaching(for: session, at: 30)
        let didStartCaching = await waitUntil { worker.createVodAssetCallCount == 1 }
        XCTAssertTrue(didStartCaching)

        XCTAssertEqual(worker.createVodAssetCallCount, 1)
        XCTAssertEqual(session.playbackSource, .remote)
    }

    private func fixtureNode() -> LibraryNode {
        LibraryNode(
            type: "video",
            itemID: "video:test",
            displayName: "Movie",
            relativePath: "Movie.mkv",
            children: nil
        )
    }

    private func fixtureDetail() -> ItemDetailResponse {
        ItemDetailResponse(
            itemID: "video:test",
            title: "Movie",
            relativePath: "Movie.mkv",
            fileName: "Movie.mkv",
            sourceSignature: "123:456",
            metadata: MediaMetadata(
                container: "matroska",
                durationSeconds: 180,
                width: 1920,
                height: 1080,
                resolution: "1920x1080",
                audioStreams: [],
                sizeBytes: 1024
            )
        )
    }

    private func fixturePlaybackSession(url: String) -> PlaybackSessionResponse {
        PlaybackSessionResponse(
            sessionID: UUID().uuidString,
            playlistURL: url,
            ready: true,
            bufferedSegmentCount: 2,
            encoder: "copy"
        )
    }

    private func makeTemporaryFile(named name: String) throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + "-" + name)
        try Data("cached".utf8).write(to: url)
        return url
    }

    private func waitUntil(
        timeout: Duration = .seconds(2),
        pollInterval: Duration = .milliseconds(25),
        condition: @escaping () -> Bool
    ) async -> Bool {
        let deadline = clock.now + timeout
        while clock.now < deadline {
            if condition() {
                return true
            }
            try? await Task.sleep(for: pollInterval)
        }
        return condition()
    }
}

private final class MockControlServer: ControlServing {
    var onStatusText: ((String) -> Void)?
    var onWorkerConnected: ((String) -> Void)?
    var onWorkerDisconnected: ((String) -> Void)?

    func start() {}
    func restart() {}
    func stop() {}
}

private final class MockPlaybackPositionStore: PlaybackPositionStoring {
    var values: [String: Double]

    init(values: [String: Double] = [:]) {
        self.values = values
    }

    func position(for itemID: String) -> Double? {
        values[itemID]
    }

    func setPosition(_ seconds: Double?, for itemID: String) {
        if let seconds {
            values[itemID] = seconds
        } else {
            values.removeValue(forKey: itemID)
        }
    }
}

private final class MockCacheStore: VideoCacheStoring {
    var completeFiles: [String: URL] = [:]
    var entries: [CachedVideoEntry] = []

    func cleanupExpired() {}

    func cachedFileURL(itemID: String, sourceSignature: String) -> URL? {
        completeFiles["\(itemID)|\(sourceSignature)"]
    }

    func latestEntry(for itemID: String) -> CachedVideoEntry? {
        entries.first { $0.itemID == itemID }
    }

    func markAccess(itemID: String, sourceSignature: String) {}

    func startPartialDownload(detail: ItemDetailResponse, sourceSignature: String) throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".mp4")
        FileManager.default.createFile(atPath: url.path, contents: nil)
        return url
    }

    func updatePartialDownload(itemID: String, sourceSignature: String, byteSize: Int64) {}

    func finalizePartialDownload(itemID: String, sourceSignature: String) throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".mp4")
        try Data("final".utf8).write(to: url)
        completeFiles["\(itemID)|\(sourceSignature)"] = url
        return url
    }

    func completeEntries() -> [CachedVideoEntry] {
        entries.filter(\.isComplete)
    }
}

private final class MockWorkerClient: WorkerServing {
    var itemDetail: ItemDetailResponse?
    var libraryTree = LibraryTreeResponse(
        generatedAt: 0,
        signature: "sig",
        root: LibraryNode(type: "folder", itemID: "folder:root", displayName: "downloads", relativePath: "", children: [])
    )
    var playbackSessionResults: [Result<PlaybackSessionResponse, Error>] = []
    var vodAssetCreateResult: Result<VodAssetResponse, Error> = .failure(MockError.failed)
    var vodStatusResult: Result<VodAssetResponse, Error> = .failure(MockError.failed)
    var fetchItemDetailDelay: Duration?
    var playbackSessionDelay: Duration?
    var createVodAssetDelay: Duration?

    private(set) var fetchItemDetailCallCount = 0
    private(set) var createPlaybackSessionCallCount = 0
    private(set) var createVodAssetCallCount = 0

    func fetchLibraryTree() async throws -> LibraryTreeResponse {
        libraryTree
    }

    func fetchItemDetail(itemID: String) async throws -> ItemDetailResponse {
        fetchItemDetailCallCount += 1
        if let fetchItemDetailDelay {
            try? await Task.sleep(for: fetchItemDetailDelay)
        }
        guard let itemDetail else { throw MockError.failed }
        return itemDetail
    }

    func createPlaybackSession(itemID: String) async throws -> PlaybackSessionResponse {
        createPlaybackSessionCallCount += 1
        if let playbackSessionDelay {
            try? await Task.sleep(for: playbackSessionDelay)
        }
        guard !playbackSessionResults.isEmpty else { throw MockError.failed }
        return try playbackSessionResults.removeFirst().get()
    }

    func createVodAsset(itemID: String) async throws -> VodAssetResponse {
        createVodAssetCallCount += 1
        if let createVodAssetDelay {
            try? await Task.sleep(for: createVodAssetDelay)
        }
        return try vodAssetCreateResult.get()
    }

    func fetchVodAssetStatus(assetID: String) async throws -> VodAssetResponse {
        try vodStatusResult.get()
    }
}

private enum MockError: Error {
    case failed
}
