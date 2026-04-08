import Foundation

protocol WorkerServing {
    func fetchLibraryTree() async throws -> LibraryTreeResponse
    func fetchItemDetail(itemID: String) async throws -> ItemDetailResponse
    func createPlaybackSession(itemID: String) async throws -> PlaybackSessionResponse
    func createVodAsset(itemID: String) async throws -> VodAssetResponse
    func fetchVodAssetStatus(assetID: String) async throws -> VodAssetResponse
}

struct WorkerClient: WorkerServing {
    let baseURL: URL
    private static let librarySession: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 8
        configuration.timeoutIntervalForResource = 20
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.waitsForConnectivity = false
        return URLSession(configuration: configuration)
    }()
    private static let playbackSession: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 120
        configuration.timeoutIntervalForResource = 120
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.waitsForConnectivity = false
        return URLSession(configuration: configuration)
    }()

    func fetchLibraryTree() async throws -> LibraryTreeResponse {
        try await get(path: "library/tree")
    }

    func fetchItemDetail(itemID: String) async throws -> ItemDetailResponse {
        try await get(path: "library/items/\(itemID)")
    }

    func createPlaybackSession(itemID: String) async throws -> PlaybackSessionResponse {
        guard let url = URL(string: "sessions", relativeTo: baseURL) else {
            throw URLError(.badURL)
        }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.addValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(PlaybackSessionCreateRequest(itemID: itemID))
        let (data, response) = try await Self.playbackSession.data(for: request)
        try validate(response: response, data: data)
        return try JSONDecoder().decode(PlaybackSessionResponse.self, from: data)
    }

    func createVodAsset(itemID: String) async throws -> VodAssetResponse {
        guard let url = URL(string: "vod/assets", relativeTo: baseURL) else {
            throw URLError(.badURL)
        }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.addValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(VodAssetCreateRequest(itemID: itemID))
        let (data, response) = try await Self.playbackSession.data(for: request)
        try validate(response: response, data: data)
        return try JSONDecoder().decode(VodAssetResponse.self, from: data)
    }

    func fetchVodAssetStatus(assetID: String) async throws -> VodAssetResponse {
        guard let url = URL(string: "vod/assets/\(assetID)/status", relativeTo: baseURL) else {
            throw URLError(.badURL)
        }
        let (data, response) = try await Self.playbackSession.data(from: url)
        try validate(response: response, data: data)
        return try JSONDecoder().decode(VodAssetResponse.self, from: data)
    }

    private func get<T: Decodable>(path: String) async throws -> T {
        guard let url = URL(string: path, relativeTo: baseURL) else {
            throw URLError(.badURL)
        }
        let (data, response) = try await Self.librarySession.data(from: url)
        try validate(response: response, data: data)
        return try JSONDecoder().decode(T.self, from: data)
    }

    private func validate(response: URLResponse, data: Data) throws {
        guard let http = response as? HTTPURLResponse else {
            throw URLError(.badServerResponse)
        }
        guard (200 ... 299).contains(http.statusCode) else {
            let body = String(data: data, encoding: .utf8) ?? "Unknown server error"
            throw NSError(domain: "WorkerClient", code: http.statusCode, userInfo: [NSLocalizedDescriptionKey: body])
        }
    }
}
