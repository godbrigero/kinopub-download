import AVKit
import SwiftUI

struct PlayerView: View {
    @EnvironmentObject private var model: AppModel
    @ObservedObject var session: PlayerSession
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var overlayController = PlayerOverlayController()

    @State private var currentSeconds: Double = 0
    @State private var displayedSeconds: Double = 0
    @State private var isScrubbing = false
    @State private var isPlaying = true
    @State private var dragOffsetY: CGFloat = 0

    private var timelineDuration: Double? {
        PlaybackTimeline.displayDuration(
            expectedDuration: session.detail.metadata.durationSeconds,
            currentSeconds: currentSeconds
        )
    }

    private var shouldShowSpinner: Bool {
        session.playbackState == .loading || session.playbackState == .reconnecting
    }

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()

            NativePlayerController(
                player: session.player,
                resumePositionSeconds: session.effectiveSeekTargetSeconds,
                shouldPlayWhenReady: session.shouldPlayWhenReady,
                onReady: {
                    session.playbackState = .ready
                    resetDisplayedTimeline()
                },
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
            .id(ObjectIdentifier(session.player))
            .ignoresSafeArea()

            Color.clear
                .contentShape(Rectangle())
                .ignoresSafeArea()
                .onTapGesture {
                    overlayController.handleSurfaceTap()
                }

            if shouldShowSpinner {
                ProgressView()
                    .controlSize(.large)
                    .tint(.white)
                    .frame(width: 68, height: 68)
                    .background(Color.white.opacity(0.08), in: Circle())
            }

            if overlayController.areControlsVisible {
                playerChrome
                    .transition(.opacity)
            }

            if let errorMessage = model.errorMessage, overlayController.areControlsVisible {
                VStack {
                    Spacer()
                    Text(errorMessage)
                        .font(.footnote.weight(.medium))
                        .foregroundStyle(.white)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 10)
                        .background(Color.red.opacity(0.82), in: Capsule())
                        .padding(.bottom, 124)
                }
                .transition(.opacity)
            }
        }
        .offset(y: max(0, dragOffsetY))
        .statusBarHidden()
        .preferredColorScheme(.dark)
        .animation(.easeInOut(duration: 0.18), value: overlayController.areControlsVisible)
        .animation(.spring(response: 0.25, dampingFraction: 0.85), value: dragOffsetY)
        .gesture(swipeToDismissGesture)
        .onAppear {
            configureAudioSession()
            resetDisplayedTimeline()
            isPlaying = session.shouldPlayWhenReady
            overlayController.beginSession()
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
        .onReceive(session.$player) { _ in
            resetDisplayedTimeline()
            isPlaying = session.shouldPlayWhenReady
            overlayController.beginSession()
        }
        .onReceive(session.$resumePositionSeconds) { _ in
            if !isScrubbing {
                resetDisplayedTimeline()
            }
        }
        .onReceive(session.$pendingSeekSeconds) { _ in
            if !isScrubbing {
                resetDisplayedTimeline()
            }
        }
        .onReceive(session.$shouldPlayWhenReady) { shouldPlay in
            isPlaying = shouldPlay
        }
    }

    private var playerChrome: some View {
        VStack {
            HStack {
                Button {
                    closePlayerImmediately()
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 18, weight: .semibold))
                        .frame(width: 44, height: 44)
                        .background(Color.black.opacity(0.38), in: Circle())
                }

                Spacer()

                AirPlayRoutePicker()
                    .frame(width: 44, height: 44)
                    .background(Color.black.opacity(0.38), in: Circle())
            }
            .foregroundStyle(.white)
            .padding(.horizontal, 18)
            .padding(.top, 10)

            Spacer()

            HStack(spacing: 24) {
                skipButton(systemImage: "gobackward.15") {
                    seek(by: -15)
                }

                Button {
                    togglePlayback()
                } label: {
                    Image(systemName: isPlaying ? "pause.fill" : "play.fill")
                        .font(.system(size: 26, weight: .bold))
                        .frame(width: 68, height: 68)
                        .background(Color.white.opacity(0.14), in: Circle())
                }

                skipButton(systemImage: "goforward.15") {
                    seek(by: 15)
                }
            }
            .foregroundStyle(.white)
            .padding(.bottom, 28)

            VStack(spacing: 8) {
                timelineSlider

                HStack {
                    Text(PlaybackTimeline.format(seconds: displayedSeconds))
                    Spacer()
                    Text(PlaybackTimeline.format(seconds: timelineDuration ?? displayedSeconds))
                }
                .font(.footnote.monospacedDigit())
                .foregroundStyle(.white.opacity(0.82))
            }
            .padding(.horizontal, 18)
            .padding(.bottom, 20)
        }
    }

    private func skipButton(systemImage: String, action: @escaping () -> Void) -> some View {
        Button {
            overlayController.registerInteraction()
            action()
        } label: {
            Image(systemName: systemImage)
                .font(.system(size: 19, weight: .semibold))
                .frame(width: 52, height: 52)
                .background(Color.white.opacity(0.10), in: Circle())
        }
    }

    private var timelineSlider: some View {
        let duration = max(timelineDuration ?? max(displayedSeconds, 1), 1)

        return Slider(
            value: Binding(
                get: { displayedSeconds },
                set: { displayedSeconds = $0 }
            ),
            in: 0 ... duration,
            onEditingChanged: { editing in
                overlayController.registerInteraction()
                isScrubbing = editing
                if !editing {
                    seek(to: displayedSeconds)
                }
            }
        )
        .tint(.white)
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
        let current = session.isInteractivePlaybackReady
            ? session.player.currentTime().seconds
            : session.effectiveSeekTargetSeconds
        let upperBound = timelineDuration ?? .greatestFiniteMagnitude
        let targetSeconds = min(max(0, current + delta), upperBound)
        seek(to: targetSeconds)
    }

    private func seek(to seconds: Double) {
        let clampedSeconds = PlaybackTimeline.displayCurrentTime(seconds, duration: timelineDuration)
        displayedSeconds = clampedSeconds
        currentSeconds = clampedSeconds
        session.queueSeek(seconds: clampedSeconds)

        guard session.isInteractivePlaybackReady else { return }
        session.player.seek(
            to: CMTime(seconds: clampedSeconds, preferredTimescale: 600),
            toleranceBefore: .zero,
            toleranceAfter: .zero
        )
    }

    private func togglePlayback() {
        overlayController.registerInteraction()
        session.shouldPlayWhenReady.toggle()
        isPlaying = session.shouldPlayWhenReady

        guard session.isInteractivePlaybackReady else { return }
        if session.shouldPlayWhenReady {
            session.player.play()
        } else {
            session.player.pause()
        }
    }

    private func persistCurrentPosition() {
        let currentSeconds = session.isInteractivePlaybackReady
            ? session.player.currentTime().seconds
            : session.effectiveSeekTargetSeconds
        model.savePlaybackPosition(
            for: session.detail.itemID,
            seconds: currentSeconds,
            duration: session.detail.metadata.durationSeconds
        )
    }

    private func resetDisplayedTimeline() {
        let targetSeconds = session.isInteractivePlaybackReady
            ? max(0, session.player.currentTime().seconds)
            : session.effectiveSeekTargetSeconds
        currentSeconds = targetSeconds
        displayedSeconds = PlaybackTimeline.displayCurrentTime(targetSeconds, duration: timelineDuration)
    }

    private var swipeToDismissGesture: some Gesture {
        DragGesture(minimumDistance: 12, coordinateSpace: .local)
            .onChanged { value in
                guard PlayerDismissGesture.shouldDismiss(
                    translationWidth: value.translation.width,
                    translationHeight: value.translation.height
                ) || value.translation.height > 0 else {
                    dragOffsetY = 0
                    return
                }
                dragOffsetY = value.translation.height
            }
            .onEnded { value in
                defer { dragOffsetY = 0 }
                guard PlayerDismissGesture.shouldDismiss(
                    translationWidth: value.translation.width,
                    translationHeight: value.translation.height
                ) else { return }
                closePlayerImmediately()
            }
    }

    private func closePlayerImmediately() {
        persistCurrentPosition()
        session.stopPlayback()
        model.closePlayer()
    }
}

struct NativePlayerController: UIViewControllerRepresentable {
    let player: AVPlayer
    let resumePositionSeconds: Double?
    let shouldPlayWhenReady: Bool
    let onReady: () -> Void
    let onTimeUpdate: (Double) -> Void
    let onCheckpoint: (Double) -> Void
    let onFinish: () -> Void
    let onInterruption: (Double) -> Void
    let onFailure: (String, Double) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator()
    }

    func makeUIViewController(context: Context) -> AVPlayerViewController {
        let controller = AVPlayerViewController()
        controller.player = player
        controller.showsPlaybackControls = false
        controller.allowsPictureInPicturePlayback = false
        controller.entersFullScreenWhenPlaybackBegins = false
        controller.exitsFullScreenWhenPlaybackEnds = false
        controller.updatesNowPlayingInfoCenter = true
        context.coordinator.updateBindings(
            resumePositionSeconds: resumePositionSeconds,
            shouldPlayWhenReady: shouldPlayWhenReady,
            onReady: onReady,
            onTimeUpdate: onTimeUpdate,
            onCheckpoint: onCheckpoint,
            onFinish: onFinish,
            onInterruption: onInterruption,
            onFailure: onFailure
        )
        context.coordinator.attach(to: player)
        return controller
    }

    func updateUIViewController(_ controller: AVPlayerViewController, context: Context) {
        context.coordinator.updateBindings(
            resumePositionSeconds: resumePositionSeconds,
            shouldPlayWhenReady: shouldPlayWhenReady,
            onReady: onReady,
            onTimeUpdate: onTimeUpdate,
            onCheckpoint: onCheckpoint,
            onFinish: onFinish,
            onInterruption: onInterruption,
            onFailure: onFailure
        )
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
        private var resumePositionSeconds: Double?
        private var shouldPlayWhenReady = true
        private var onReady: () -> Void = {}
        private var onTimeUpdate: (Double) -> Void = { _ in }
        private var onCheckpoint: (Double) -> Void = { _ in }
        private var onFinish: () -> Void = {}
        private var onInterruption: (Double) -> Void = { _ in }
        private var onFailure: (String, Double) -> Void = { _, _ in }
        private var timeObserver: Any?
        private var finishObserver: NSObjectProtocol?
        private var stalledObserver: NSObjectProtocol?
        private var failedObserver: NSObjectProtocol?
        private var statusObservation: NSKeyValueObservation?
        private var didApplyInitialResume = false
        private var interruptionTask: Task<Void, Never>?
        private var lastCheckpointSecond: Int = -1

        init(
            resumePositionSeconds: Double? = nil,
            shouldPlayWhenReady: Bool = true,
            onReady: @escaping () -> Void = {},
            onTimeUpdate: @escaping (Double) -> Void = { _ in },
            onCheckpoint: @escaping (Double) -> Void = { _ in },
            onFinish: @escaping () -> Void = {},
            onInterruption: @escaping (Double) -> Void = { _ in },
            onFailure: @escaping (String, Double) -> Void = { _, _ in }
        ) {
            self.resumePositionSeconds = resumePositionSeconds
            self.shouldPlayWhenReady = shouldPlayWhenReady
            self.onReady = onReady
            self.onTimeUpdate = onTimeUpdate
            self.onCheckpoint = onCheckpoint
            self.onFinish = onFinish
            self.onInterruption = onInterruption
            self.onFailure = onFailure
        }

        func updateBindings(
            resumePositionSeconds: Double?,
            shouldPlayWhenReady: Bool,
            onReady: @escaping () -> Void,
            onTimeUpdate: @escaping (Double) -> Void,
            onCheckpoint: @escaping (Double) -> Void,
            onFinish: @escaping () -> Void,
            onInterruption: @escaping (Double) -> Void,
            onFailure: @escaping (String, Double) -> Void
        ) {
            self.resumePositionSeconds = resumePositionSeconds
            self.shouldPlayWhenReady = shouldPlayWhenReady
            self.onReady = onReady
            self.onTimeUpdate = onTimeUpdate
            self.onCheckpoint = onCheckpoint
            self.onFinish = onFinish
            self.onInterruption = onInterruption
            self.onFailure = onFailure
            applyPlaybackIntentIfNeeded()
        }

        var currentResumePositionSeconds: Double? {
            resumePositionSeconds
        }

        func handleTimeUpdate(_ seconds: Double) {
            onTimeUpdate(seconds)
            let checkpointSecond = Int(seconds.rounded(.down))
            if checkpointSecond >= 0, checkpointSecond != lastCheckpointSecond, checkpointSecond % 5 == 0 {
                lastCheckpointSecond = checkpointSecond
                onCheckpoint(seconds)
            }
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
                self.handleTimeUpdate(seconds)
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
            applyPlaybackIntentIfNeeded()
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
                applyPlaybackIntent(to: player)
                return
            }
            didApplyInitialResume = true
            guard let resumePositionSeconds, resumePositionSeconds > 0 else {
                onReady()
                applyPlaybackIntent(to: player)
                return
            }
            let target = CMTime(seconds: resumePositionSeconds, preferredTimescale: 600)
            player.seek(to: target, toleranceBefore: .zero, toleranceAfter: .zero) { _ in
                self.onReady()
                self.applyPlaybackIntent(to: player)
            }
        }

        private func applyPlaybackIntentIfNeeded() {
            guard let player, didApplyInitialResume else { return }
            applyPlaybackIntent(to: player)
        }

        private func applyPlaybackIntent(to player: AVPlayer) {
            if shouldPlayWhenReady {
                player.play()
            } else {
                player.pause()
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
        picker.activeTintColor = UIColor(white: 1, alpha: 0.85)
        return picker
    }

    func updateUIView(_ uiView: AVRoutePickerView, context: Context) {}
}
