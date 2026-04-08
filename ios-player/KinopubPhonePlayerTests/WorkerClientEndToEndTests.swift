import Foundation
import XCTest
@testable import KinopubPhonePlayer

final class WorkerClientEndToEndTests: XCTestCase {
    func testWorkerClientCanBrowseLibraryAndCreatePlaybackSession() async throws {
        let baseURL = try workerBaseURL()

        let client = WorkerClient(baseURL: baseURL)
        let tree = try await client.fetchLibraryTree()
        let node = try XCTUnwrap(firstVideo(in: tree.root))

        let detail = try await client.fetchItemDetail(itemID: node.itemID)
        XCTAssertEqual(detail.itemID, node.itemID)

        let session = try await client.createPlaybackSession(itemID: node.itemID)
        XCTAssertTrue(session.ready)
        XCTAssertFalse(session.playlistURL.isEmpty)

        let playlistURL = try XCTUnwrap(URL(string: session.playlistURL))
        let (data, response) = try await URLSession.shared.data(from: playlistURL)
        let http = try XCTUnwrap(response as? HTTPURLResponse)
        XCTAssertEqual(http.statusCode, 200)
        XCTAssertTrue(String(decoding: data, as: UTF8.self).contains("#EXTM3U"))
    }

    func testWorkerClientSpamOpenRequestsReuseTheSamePlaybackSession() async throws {
        let baseURL = try workerBaseURL()

        let client = WorkerClient(baseURL: baseURL)
        let tree = try await client.fetchLibraryTree()
        let node = try XCTUnwrap(firstVideo(in: tree.root))

        async let firstSession = client.createPlaybackSession(itemID: node.itemID)
        async let secondSession = client.createPlaybackSession(itemID: node.itemID)
        let (first, second) = try await (firstSession, secondSession)

        XCTAssertEqual(first.sessionID, second.sessionID)
        XCTAssertEqual(first.playlistURL, second.playlistURL)
    }

    private func workerBaseURL() throws -> URL {
        if
            let baseURLString = ProcessInfo.processInfo.environment["KINOPUB_TEST_BASE_URL"],
            let baseURL = URL(string: baseURLString)
        {
            return baseURL
        }

        let configURL = URL(fileURLWithPath: "/tmp/kinopub-test-base-url.txt")
        if
            let baseURLString = try? String(contentsOf: configURL, encoding: .utf8)
                .trimmingCharacters(in: .whitespacesAndNewlines),
            let baseURL = URL(string: baseURLString),
            !baseURLString.isEmpty
        {
            return baseURL
        }

        throw XCTSkip("Set KINOPUB_TEST_BASE_URL or write /tmp/kinopub-test-base-url.txt to run WorkerClient end-to-end tests.")
    }

    private func firstVideo(in node: LibraryNode) -> LibraryNode? {
        if node.type == "video" {
            return node
        }
        for child in node.children ?? [] {
            if let result = firstVideo(in: child) {
                return result
            }
        }
        return nil
    }
}
