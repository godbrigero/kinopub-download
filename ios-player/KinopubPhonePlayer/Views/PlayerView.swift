import AVKit
import SwiftUI

struct PlayerView: View {
    @EnvironmentObject private var model: AppModel
    @ObservedObject var session: PlayerSession
    @Environment(\.scenePhase) private var scenePhase

    @State private var currentSeconds: Double = 0
    @State private var displayedSeconds: Double = 0
    @State private var isScrubbing = false
    @State private var isPlaying = true

    private var timelineDuration: Double? {
        PlaybackTimeline.displayDuration(
            expectedDuration: session.detail.metadata.durationSeconds,
            currentSeconds: currentSeconds
        )
    }

    var body: some View {
        ZStack {
            NativePlayerController(
                player: session.player,
                resumePositionSeconds: session.resumePositionSeconds,
                onTimeUpdate: { seconds in
                    currentSeconds = seconds
                    if !isScrubbing {
                        displayedSeconds = PlaybackTimeline.displayCurrentTime(seconds, duration: timelineDuration)
                    }
                },
                onCheckpoint: { seconds in
                    model.savePlaybackPosition(
                        for: session.detail.itemID,
                        seconds: seconds,
                        duration: session.detail.metadata.durationSeconds
                    )
                    model.maybeStartCaching(for: session, at: seconds)
                },
                onFinish: {
                    isPlaying = false
                    model.clearPlaybackPosition(for: session.detail.itemID)
                },
                onInterruption: { seconds in
                    isPlaying = false
                    model.handlePlaybackInterruption(for: session, at: seconds)
                },
                onFailure: { message, seconds in
                    isPlaying = false
                    model.handlePlaybackFailure(for: session, message: message, at: seconds)
                }
            )
            .ignoresSafeArea()

            VStack {
                HStack(spacing: 14) {
                    Button {
                        persistCurrentPosition()
                        model.closePlayer()
                    } label: {
                        Image(systemName: "xmark")
                            .font(.title2.weight(.semibold))
                            .frame(width: 52, height: 52)
                            .background(Color.black.opacity(0.45), in: Circle())
                    }

                    VStack(alignment: .leading, spacing: 4) {
                        Text(session.detail.title)
                            .font(.headline)
                            .foregroundStyle(.white)
                            .lineLimit(1)
                        Text(session.detail.relativePath)
                            .font(.footnote)
                            .foregroundStyle(.white.opacity(0.7))
                            .lineLimit(1)
                    }

                    Spacer()

                    AirPlayRoutePicker()
                        .frame(width: 52, height: 52)
                        .background(Color.black.opacity(0.45), in: Circle())
                }
                .padding(.horizontal, 20)
                .padding(.top, 10)

                Spacer()

                VStack(spacing: 16) {
                    HStack(spacing: 18) {
                        skipButton(systemImage: "gobackward.15") {
                            seek(by: -15)
                        }

                        Button {
                            togglePlayback()
                        } label: {
                            Image(systemName: isPlaying ? "pause.fill" : "play.fill")
                                .font(.system(size: 28, weight: .bold))
                                .frame(width: 72, height: 72)
                                .background(Color.white.opacity(0.14), in: Circle())
                        }

                        skipButton(systemImage: "goforward.15") {
                            seek(by: 15)
                        }
                    }
                    .foregroundStyle(.white)

                    VStack(spacing: 8) {
                        timelineSlider

                        HStack {
                            Text(PlaybackTimeline.format(seconds: displayedSeconds))
                            Spacer()
                            Text(
                                PlaybackTimeline.format(
                                    seconds: timelineDuration ?? displayedSeconds
                                )
                            )
                        }
                        .font(.footnote.monospacedDigit())
                        .foregroundStyle(.white.opacity(0.82))
                    }
                }
                .padding(.horizontal, 18)
                .padding(.vertical, 16)
                .background(Color.black.opacity(0.5), in: RoundedRectangle(cornerRadius: 26, style: .continuous))
                .padding(.horizontal, 16)
                .padding(.bottom, 24)
            }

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
                        .padding(.bottom, 140)
                }
            }
        }
        .statusBarHidden()
        .preferredColorScheme(.dark)
        .onAppear {
            configureAudioSession()
            displayedSeconds = session.resumePositionSeconds ?? 0
        }
        .onDisappear {
            persistCurrentPosition()
            session.player.pause()
            model.playerViewDidDisappear(for: session)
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

    private var timelineSlider: some View {
        let duration = timelineDuration ?? max(displayedSeconds, 1)

        return Slider(
            value: Binding(
                get: { displayedSeconds },
                set: { displayedSeconds = $0 }
            ),
            in: 0 ... max(duration, 1),
            onEditingChanged: { editing in
                isScrubbing = editing
                if !editing {
                    seek(to: displayedSeconds)
                }
            }
        )
        .tint(Color(red: 0.15, green: 0.70, blue: 0.48))
        .disabled(timelineDuration == nil)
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
        let upperBound = timelineDuration ?? .greatestFiniteMagnitude
        let targetSeconds = min(max(0, current + delta), upperBound)
        seek(to: targetSeconds)
    }

    private func seek(to seconds: Double) {
        let clampedSeconds = PlaybackTimeline.displayCurrentTime(seconds, duration: timelineDuration)
        displayedSeconds = clampedSeconds
        currentSeconds = clampedSeconds
        session.player.seek(
            to: CMTime(seconds: clampedSeconds, preferredTimescale: 600),
            toleranceBefore: .zero,
            toleranceAfter: .zero
        )
    }

    private func togglePlayback() {
        if session.player.timeControlStatus == .playing {
            session.player.pause()
            isPlaying = false
        } else {
            session.player.play()
            isPlaying = true
        }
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
    let onTimeUpdate: (Double) -> Void
    let onCheckpoint: (Double) -> Void
    let onFinish: () -> Void
    let onInterruption: (Double) -> Void
    let onFailure: (String, Double) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(
            player: player,
            resumePositionSeconds: resumePositionSeconds,
            onTimeUpdate: onTimeUpdate,
            onCheckpoint: onCheckpoint,
            onFinish: onFinish,
            onInterruption: onInterruption,
            onFailure: onFailure
        )
    }

    func makeUIViewController(context: Context) -> AVPlayerViewController {
        let controller = AVPlayerViewController()
        controller.player = player
        controller.showsPlaybackControls = false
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
        private let onTimeUpdate: (Double) -> Void
        private let onCheckpoint: (Double) -> Void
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
        private var lastCheckpointSecond: Int = -1

        init(
            player: AVPlayer,
            resumePositionSeconds: Double?,
            onTimeUpdate: @escaping (Double) -> Void,
            onCheckpoint: @escaping (Double) -> Void,
            onFinish: @escaping () -> Void,
            onInterruption: @escaping (Double) -> Void,
            onFailure: @escaping (String, Double) -> Void
        ) {
            self.player = player
            self.resumePositionSeconds = resumePositionSeconds
            self.onTimeUpdate = onTimeUpdate
            self.onCheckpoint = onCheckpoint
            self.onFinish = onFinish
            self.onInterruption = onInterruption
            self.onFailure = onFailure
        }

        func attach(to player: AVPlayer) {
            detach()
            self.player = player
            player.currentItem?.preferredForwardBufferDuration = 24
            timeObserver = player.addPeriodicTimeObserver(
                forInterval: CMTime(seconds: 0.5, preferredTimescale: 600),
                queue: .main
            ) { [weak self] time in
                guard let self else { return }
                let seconds = time.seconds
                guard seconds.isFinite else { return }
                self.onTimeUpdate(seconds)
                let checkpointSecond = Int(seconds.rounded(.down))
                if checkpointSecond >= 0, checkpointSecond != self.lastCheckpointSecond, checkpointSecond % 5 == 0 {
                    self.lastCheckpointSecond = checkpointSecond
                    self.onCheckpoint(seconds)
                }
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
            lastCheckpointSecond = -1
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

private struct AirPlayRoutePicker: UIViewRepresentable {
    func makeUIView(context: Context) -> AVRoutePickerView {
        let picker = AVRoutePickerView()
        picker.prioritizesVideoDevices = true
        picker.tintColor = .white
        picker.activeTintColor = UIColor(red: 0.15, green: 0.70, blue: 0.48, alpha: 1)
        return picker
    }

    func updateUIView(_ uiView: AVRoutePickerView, context: Context) {}
}
