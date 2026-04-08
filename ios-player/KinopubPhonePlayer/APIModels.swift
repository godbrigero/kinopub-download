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

struct ControlMessage: Codable, Hashable {
    let type: String
}

enum PlaybackSource: String {
    case remote
    case local
}

final class PlayerSession: ObservableObject, Identifiable {
    let id = UUID()
    let detail: ItemDetailResponse
    let sourceSignature: String
    let remoteStreamURL: URL?
    @Published var localFileURL: URL?
    @Published var player: AVPlayer
    @Published var resumePositionSeconds: Double?
    @Published var playbackSource: PlaybackSource
    @Published var cacheDownloadStarted = false

    init(
        detail: ItemDetailResponse,
        sourceSignature: String,
        playbackURL: URL,
        playbackSource: PlaybackSource,
        resumePositionSeconds: Double?,
        remoteStreamURL: URL?,
        localFileURL: URL?
    ) {
        self.detail = detail
        self.sourceSignature = sourceSignature
        self.resumePositionSeconds = resumePositionSeconds
        self.playbackSource = playbackSource
        self.remoteStreamURL = remoteStreamURL
        self.localFileURL = localFileURL
        self.player = PlayerSession.makePlayer(for: playbackURL)
    }

    var isRemote: Bool {
        playbackSource == .remote
    }

    func noteCachedFile(_ fileURL: URL) {
        localFileURL = fileURL
    }

    func switchToLocal(fileURL: URL, resumePositionSeconds: Double?) {
        localFileURL = fileURL
        playbackSource = .local
        self.resumePositionSeconds = resumePositionSeconds
        player.pause()
        player = Self.makePlayer(for: fileURL)
    }

    private static func makePlayer(for url: URL) -> AVPlayer {
        let player = AVPlayer(url: url)
        player.automaticallyWaitsToMinimizeStalling = true
        player.allowsExternalPlayback = true
        return player
    }
}
