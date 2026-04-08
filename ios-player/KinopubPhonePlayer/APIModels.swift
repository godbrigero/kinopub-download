import AVFoundation
import Foundation

struct LibraryTreeResponse: Decodable {
    let generatedAt: Double
    let signature: String
    let root: LibraryNode

    enum CodingKeys: String, CodingKey {
        case generatedAt = "generated_at"
        case signature
        case root
    }
}

struct LibraryNode: Decodable, Identifiable, Hashable {
    let type: String
    let itemID: String
    let displayName: String
    let relativePath: String
    let children: [LibraryNode]?

    var id: String { itemID }
    var isFolder: Bool { type == "folder" }

    enum CodingKeys: String, CodingKey {
        case type
        case itemID = "item_id"
        case displayName = "display_name"
        case relativePath = "relative_path"
        case children
    }
}

struct ItemDetailResponse: Decodable {
    let itemID: String
    let title: String
    let relativePath: String
    let fileName: String
    let sourceSignature: String
    let metadata: MediaMetadata

    enum CodingKeys: String, CodingKey {
        case itemID = "item_id"
        case title
        case relativePath = "relative_path"
        case fileName = "file_name"
        case sourceSignature = "source_signature"
        case metadata
    }
}

struct PlaybackSessionResponse: Decodable {
    let sessionID: String
    let playlistURL: String
    let ready: Bool
    let bufferedSegmentCount: Int
    let encoder: String?

    enum CodingKeys: String, CodingKey {
        case sessionID = "session_id"
        case playlistURL = "playlist_url"
        case ready
        case bufferedSegmentCount = "buffered_segment_count"
        case encoder
    }
}

struct MediaMetadata: Decodable {
    let container: String?
    let durationSeconds: Double?
    let width: Int?
    let height: Int?
    let resolution: String?
    let audioStreams: [AudioStream]
    let sizeBytes: Int?

    enum CodingKeys: String, CodingKey {
        case container
        case durationSeconds = "duration_seconds"
        case width
        case height
        case resolution
        case audioStreams = "audio_streams"
        case sizeBytes = "size_bytes"
    }
}

struct AudioStream: Decodable, Hashable {
    let index: Int?
    let codec: String?
    let channels: Int?
    let language: String?
}

struct VodAssetResponse: Decodable {
    let assetID: String
    let streamURL: String
    let ready: Bool
    let cachedOnPi: Bool
    let sourceSignature: String
    let bytesReady: Int
    let contentLength: Int?
    let encoder: String?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case assetID = "asset_id"
        case streamURL = "stream_url"
        case ready
        case cachedOnPi = "cached_on_pi"
        case sourceSignature = "source_signature"
        case bytesReady = "bytes_ready"
        case contentLength = "content_length"
        case encoder
        case error
    }
}

struct VodAssetCreateRequest: Encodable {
    let itemID: String

    enum CodingKeys: String, CodingKey {
        case itemID = "item_id"
    }
}

struct PlaybackSessionCreateRequest: Encodable {
    let itemID: String

    enum CodingKeys: String, CodingKey {
        case itemID = "item_id"
    }
}

struct ControlMessage: Codable, Hashable {
    let type: String
}

enum PlaybackSource: String {
    case remote
    case local
}

enum PlayerPlaybackState: Equatable {
    case loading
    case ready
    case reconnecting
    case failed
}

enum PlayerDismissGesture {
    static let minimumDismissDistance: CGFloat = 120
    static let directionalRatio: CGFloat = 1.2

    static func shouldDismiss(translationWidth: CGFloat, translationHeight: CGFloat) -> Bool {
        guard translationHeight >= minimumDismissDistance else { return false }
        return translationHeight > abs(translationWidth) * directionalRatio
    }
}

enum PlaybackTimeline {
    static func displayDuration(expectedDuration: Double?, currentSeconds: Double) -> Double? {
        if let expectedDuration, expectedDuration.isFinite, expectedDuration > 0 {
            return max(expectedDuration, max(0, currentSeconds))
        }
        let currentSeconds = max(0, currentSeconds)
        return currentSeconds > 0 ? currentSeconds : nil
    }

    static func displayCurrentTime(_ currentSeconds: Double, duration: Double?) -> Double {
        let currentSeconds = max(0, currentSeconds)
        guard let duration, duration.isFinite, duration > 0 else {
            return currentSeconds
        }
        return min(currentSeconds, duration)
    }

    static func progress(currentSeconds: Double, duration: Double?) -> Double {
        guard let duration, duration.isFinite, duration > 0 else {
            return 0
        }
        return displayCurrentTime(currentSeconds, duration: duration) / duration
    }

    static func format(seconds: Double) -> String {
        let totalSeconds = max(0, Int(seconds.rounded(.down)))
        let hours = totalSeconds / 3600
        let minutes = (totalSeconds % 3600) / 60
        let seconds = totalSeconds % 60

        if hours > 0 {
            return String(format: "%d:%02d:%02d", hours, minutes, seconds)
        }
        return String(format: "%d:%02d", minutes, seconds)
    }
}

@MainActor
final class PlayerOverlayController: ObservableObject {
    @Published private(set) var areControlsVisible = true

    private let idleTimeoutSeconds: Double
    private var autoHideTask: Task<Void, Never>?

    init(idleTimeoutSeconds: Double = 3) {
        self.idleTimeoutSeconds = idleTimeoutSeconds
    }

    func beginSession() {
        showAndSchedule()
    }

    func registerInteraction() {
        showAndSchedule()
    }

    func handleSurfaceTap() {
        if areControlsVisible {
            hide()
        } else {
            showAndSchedule()
        }
    }

    func hide() {
        autoHideTask?.cancel()
        autoHideTask = nil
        areControlsVisible = false
    }

    func showAndSchedule() {
        autoHideTask?.cancel()
        areControlsVisible = true
        autoHideTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(self?.idleTimeoutSeconds ?? 3))
            guard !Task.isCancelled else { return }
            await MainActor.run {
                self?.areControlsVisible = false
                self?.autoHideTask = nil
            }
        }
    }

    deinit {
        autoHideTask?.cancel()
    }
}

final class PlayerSession: ObservableObject, Identifiable {
    let id = UUID()
    @Published var detail: ItemDetailResponse
    var sourceSignature: String
    @Published var remotePlaylistURL: URL?
    @Published var localFileURL: URL?
    @Published var player: AVPlayer
    @Published var resumePositionSeconds: Double?
    @Published var playbackSource: PlaybackSource
    @Published var playbackState: PlayerPlaybackState
    @Published var pendingSeekSeconds: Double?
    @Published var shouldPlayWhenReady: Bool
    @Published var cacheDownloadStarted = false

    init(
        detail: ItemDetailResponse,
        sourceSignature: String,
        playbackURL: URL? = nil,
        playbackSource: PlaybackSource,
        resumePositionSeconds: Double?,
        remotePlaylistURL: URL?,
        localFileURL: URL?,
        playbackState: PlayerPlaybackState,
        shouldPlayWhenReady: Bool = true
    ) {
        self.detail = detail
        self.sourceSignature = sourceSignature
        self.resumePositionSeconds = resumePositionSeconds
        self.playbackSource = playbackSource
        self.remotePlaylistURL = remotePlaylistURL
        self.localFileURL = localFileURL
        self.playbackState = playbackState
        self.pendingSeekSeconds = resumePositionSeconds
        self.shouldPlayWhenReady = shouldPlayWhenReady
        self.player = PlayerSession.makePlayer(for: playbackURL)
    }

    var isRemote: Bool {
        playbackSource == .remote
    }

    var isInteractivePlaybackReady: Bool {
        playbackState == .ready && player.currentItem != nil
    }

    var effectiveSeekTargetSeconds: Double {
        max(0, pendingSeekSeconds ?? resumePositionSeconds ?? 0)
    }

    func noteCachedFile(_ fileURL: URL) {
        localFileURL = fileURL
    }

    func updateDetail(_ detail: ItemDetailResponse) {
        self.detail = detail
        sourceSignature = detail.sourceSignature
    }

    func queueSeek(seconds: Double) {
        let upperBound = detail.metadata.durationSeconds ?? .greatestFiniteMagnitude
        let clamped = min(max(0, seconds), upperBound)
        pendingSeekSeconds = clamped
        resumePositionSeconds = clamped
    }

    func switchToRemote(playbackURL: URL, resumePositionSeconds: Double?) {
        remotePlaylistURL = playbackURL
        playbackSource = .remote
        self.resumePositionSeconds = resumePositionSeconds
        pendingSeekSeconds = resumePositionSeconds
        playbackState = .loading
        player.pause()
        player = Self.makePlayer(for: playbackURL)
    }

    func switchToLocal(fileURL: URL, resumePositionSeconds: Double?) {
        localFileURL = fileURL
        playbackSource = .local
        remotePlaylistURL = nil
        self.resumePositionSeconds = resumePositionSeconds
        pendingSeekSeconds = resumePositionSeconds
        playbackState = .ready
        player.pause()
        player = Self.makePlayer(for: fileURL)
    }

    func stopPlayback() {
        shouldPlayWhenReady = false
        player.pause()
        player.replaceCurrentItem(with: nil)
    }

    private static func makePlayer(for url: URL?) -> AVPlayer {
        let player: AVPlayer
        if let url {
            player = AVPlayer(url: url)
        } else {
            player = AVPlayer()
        }
        player.automaticallyWaitsToMinimizeStalling = true
        player.allowsExternalPlayback = true
        return player
    }
}
