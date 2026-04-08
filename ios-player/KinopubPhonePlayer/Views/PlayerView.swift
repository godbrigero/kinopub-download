import AVKit
import SwiftUI

struct PlayerView: View {
    @EnvironmentObject private var model: AppModel
    @ObservedObject var session: PlayerSession
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        ZStack {
            NativePlayerController(
                player: session.player,
                resumePositionSeconds: session.resumePositionSeconds,
                onProgress: { seconds in
                    model.savePlaybackPosition(
                        for: session.detail.itemID,
                        seconds: seconds,
                        duration: session.detail.metadata.durationSeconds
                    )
                    model.maybeStartCaching(for: session, at: seconds)
                },
                onFinish: {
                    model.clearPlaybackPosition(for: session.detail.itemID)
                },
                onInterruption: { seconds in
                    model.handlePlaybackInterruption(for: session, at: seconds)
                },
                onFailure: { message, seconds in
                    model.handlePlaybackFailure(for: session, message: message, at: seconds)
                }
            )
            .ignoresSafeArea()

            if let errorMessage = model.errorMessage {
                VStack {
                    Spacer()
                    Text(errorMessage)
                        .font(.footnote.weight(.medium))
                        .foregroundStyle(.white)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 10)
                        .background(Color.red.opacity(0.85), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                        .padding(.horizontal, 16)
                        .padding(.bottom, 28)
                }
            }

            /*VStack {
                HStack {
                    Spacer()
                    Button {
                        persistCurrentPosition()
                        model.closePlayer()
                    } label: {
                        Text("Done")
                            .font(.headline)
                            .padding(.horizontal, 18)
                            .padding(.vertical, 10)
                            .background(.ultraThinMaterial, in: Capsule())
                    }
                }
                .padding(.horizontal, 20)
                .padding(.top, 10)

                Spacer()

                HStack(spacing: 18) {
                    skipButton(systemImage: "gobackward.15") {
                        seek(by: -15)
                    }

                    VStack(alignment: .leading, spacing: 4) {
                        Text(session.detail.title)
                            .font(.headline)
                            .lineLimit(1)
                        Text(session.detail.relativePath)
                            .font(.footnote)
                            .foregroundStyle(.white.opacity(0.65))
                            .lineLimit(1)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)

                    skipButton(systemImage: "goforward.15") {
                        seek(by: 15)
                    }
                }
                .padding(.horizontal, 18)
                .padding(.vertical, 14)
                .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 26, style: .continuous))
                .padding(.horizontal, 16)
                .padding(.bottom, 20)
            }*/
        }
        .statusBarHidden()
        .preferredColorScheme(.dark)
        .onAppear {
            configureAudioSession()
        }
        .onDisappear {
            persistCurrentPosition()
            session.player.pause()
        }
        .onChange(of: scenePhase) {
            if scenePhase != .active {
                persistCurrentPosition()
            }
        }
    }

    private func skipButton(systemImage: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: systemImage)
                .font(.title2.weight(.semibold))
                .frame(width: 52, height: 52)
                .background(Color.white.opacity(0.12), in: Circle())
        }
        .foregroundStyle(.white)
    }

    private func configureAudioSession() {
        do {
            try AVAudioSession.sharedInstance().setCategory(.playback, mode: .moviePlayback, options: [])
            try AVAudioSession.sharedInstance().setActive(true)
        } catch {
            // Keep playback running even if audio session promotion fails.
        }
    }

    private func seek(by delta: Double) {
        let current = session.player.currentTime().seconds
        let duration = session.player.currentItem?.duration.seconds
        let upperBound = (duration?.isFinite == true) ? max(0, duration ?? 0) : .greatestFiniteMagnitude
        let targetSeconds = min(max(0, current + delta), upperBound)
        session.player.seek(to: CMTime(seconds: targetSeconds, preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
    }

    private func persistCurrentPosition() {
        let currentSeconds = session.player.currentTime().seconds
        model.savePlaybackPosition(
            for: session.detail.itemID,
            seconds: currentSeconds,
            duration: session.detail.metadata.durationSeconds
        )
    }
}

private struct NativePlayerController: UIViewControllerRepresentable {
    let player: AVPlayer
    let resumePositionSeconds: Double?
    let onProgress: (Double) -> Void
    let onFinish: () -> Void
    let onInterruption: (Double) -> Void
    let onFailure: (String, Double) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(
            player: player,
            resumePositionSeconds: resumePositionSeconds,
            onProgress: onProgress,
            onFinish: onFinish,
            onInterruption: onInterruption,
            onFailure: onFailure
        )
    }

    func makeUIViewController(context: Context) -> AVPlayerViewController {
        let controller = AVPlayerViewController()
        controller.player = player
        controller.showsPlaybackControls = true
        controller.allowsPictureInPicturePlayback = false
        controller.entersFullScreenWhenPlaybackBegins = false
        controller.exitsFullScreenWhenPlaybackEnds = false
        controller.updatesNowPlayingInfoCenter = true
        context.coordinator.attach(to: player)
        return controller
    }

    func updateUIViewController(_ controller: AVPlayerViewController, context: Context) {
        if controller.player !== player {
            controller.player = player
            context.coordinator.attach(to: player)
        }
    }

    static func dismantleUIViewController(_ controller: AVPlayerViewController, coordinator: Coordinator) {
        coordinator.detach()
        controller.player = nil
    }

    final class Coordinator {
        private var player: AVPlayer?
        private let resumePositionSeconds: Double?
        private let onProgress: (Double) -> Void
        private let onFinish: () -> Void
        private let onInterruption: (Double) -> Void
        private let onFailure: (String, Double) -> Void
        private var timeObserver: Any?
        private var finishObserver: NSObjectProtocol?
        private var stalledObserver: NSObjectProtocol?
        private var failedObserver: NSObjectProtocol?
        private var statusObservation: NSKeyValueObservation?
        private var didApplyInitialResume = false
        private var interruptionTask: Task<Void, Never>?

        init(
            player: AVPlayer,
            resumePositionSeconds: Double?,
            onProgress: @escaping (Double) -> Void,
            onFinish: @escaping () -> Void,
            onInterruption: @escaping (Double) -> Void,
            onFailure: @escaping (String, Double) -> Void
        ) {
            self.player = player
            self.resumePositionSeconds = resumePositionSeconds
            self.onProgress = onProgress
            self.onFinish = onFinish
            self.onInterruption = onInterruption
            self.onFailure = onFailure
        }

        func attach(to player: AVPlayer) {
            detach()
            self.player = player
            player.currentItem?.preferredForwardBufferDuration = 6
            timeObserver = player.addPeriodicTimeObserver(
                forInterval: CMTime(seconds: 5, preferredTimescale: 600),
                queue: .main
            ) { [weak self] time in
                self?.onProgress(time.seconds)
            }
            finishObserver = NotificationCenter.default.addObserver(
                forName: .AVPlayerItemDidPlayToEndTime,
                object: player.currentItem,
                queue: .main
            ) { [weak self] _ in
                self?.onFinish()
            }
            stalledObserver = NotificationCenter.default.addObserver(
                forName: .AVPlayerItemPlaybackStalled,
                object: player.currentItem,
                queue: .main
            ) { [weak self] _ in
                self?.scheduleInterruptionCheck(for: player)
            }
            failedObserver = NotificationCenter.default.addObserver(
                forName: .AVPlayerItemFailedToPlayToEndTime,
                object: player.currentItem,
                queue: .main
            ) { [weak self] _ in
                guard let self else { return }
                self.onFailure(Self.describeFailure(for: player.currentItem), player.currentTime().seconds)
            }
            statusObservation = player.currentItem?.observe(\.status, options: [.initial, .new]) { [weak self] item, _ in
                guard let self else { return }
                switch item.status {
                case .readyToPlay:
                    self.applyInitialResumeIfNeeded(on: player)
                case .failed:
                    self.onFailure(Self.describeFailure(for: item), player.currentTime().seconds)
                default:
                    break
                }
            }
            if player.currentItem == nil {
                player.play()
            }
        }

        func detach() {
            if let timeObserver, let player {
                player.removeTimeObserver(timeObserver)
            }
            timeObserver = nil
            statusObservation?.invalidate()
            statusObservation = nil
            didApplyInitialResume = false
            interruptionTask?.cancel()
            interruptionTask = nil

            if let finishObserver {
                NotificationCenter.default.removeObserver(finishObserver)
            }
            finishObserver = nil
            if let stalledObserver {
                NotificationCenter.default.removeObserver(stalledObserver)
            }
            stalledObserver = nil
            if let failedObserver {
                NotificationCenter.default.removeObserver(failedObserver)
            }
            failedObserver = nil
        }

        private func applyInitialResumeIfNeeded(on player: AVPlayer) {
            guard !didApplyInitialResume else {
                player.play()
                return
            }
            didApplyInitialResume = true
            guard let resumePositionSeconds, resumePositionSeconds > 0 else {
                player.play()
                return
            }
            let target = CMTime(seconds: resumePositionSeconds, preferredTimescale: 600)
            player.seek(to: target, toleranceBefore: .zero, toleranceAfter: .zero) { _ in
                player.play()
            }
        }

        private func scheduleInterruptionCheck(for player: AVPlayer) {
            interruptionTask?.cancel()
            interruptionTask = Task { [weak self] in
                try? await Task.sleep(for: .seconds(5))
                guard let self else { return }
                guard player.timeControlStatus != .playing else { return }
                self.onInterruption(player.currentTime().seconds)
            }
        }

        private static func describeFailure(for item: AVPlayerItem?) -> String {
            if let error = item?.error {
                return "Playback failed: \(error.localizedDescription)"
            }
            if let event = item?.errorLog()?.events.last {
                return "Playback failed: \(event.errorComment ?? event.errorStatusCode.description)"
            }
            return "Playback failed because the video could not be opened."
        }

        deinit {
            detach()
        }
    }
}
