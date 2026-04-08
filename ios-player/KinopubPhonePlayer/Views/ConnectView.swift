import SwiftUI

struct ConnectView: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        NavigationStack {
            GeometryReader { proxy in
                ZStack {
                    LinearGradient(
                        colors: [
                            Color.black,
                            Color(red: 0.08, green: 0.09, blue: 0.14),
                            Color(red: 0.10, green: 0.19, blue: 0.17),
                        ],
                        startPoint: .top,
                        endPoint: .bottom
                    )
                    .ignoresSafeArea()

                    ScrollView(.vertical) {
                        VStack(alignment: .leading, spacing: 20) {
                            VStack(alignment: .leading, spacing: 8) {
                                Text("Connect")
                                    .font(.system(size: 40, weight: .bold, design: .rounded))
                                    .foregroundStyle(.white)
                                Text("Join the Kinopub Pi hotspot, then let Bonjour discovery find the worker and stream over local HLS while the phone caches full copies in the background.")
                                    .font(.subheadline)
                                    .foregroundStyle(.white.opacity(0.72))
                            }
                            .padding(.top, 12)

                            ConnectCard(title: "Status") {
                                ConnectFactRow(label: "Listener", value: model.connectionHeadline)
                                ConnectFactRow(label: "Mode", value: model.activeConnectionMode)
                                ConnectFactRow(label: "Worker", value: model.workerHost ?? "Not connected", accent: model.workerHost != nil)
                                Text(model.connectionDetail)
                                    .font(.footnote)
                                    .foregroundStyle(.white.opacity(0.68))
                                    .fixedSize(horizontal: false, vertical: true)

                                Button {
                                    model.retryDiscovery()
                                } label: {
                                    Text("Retry Discovery")
                                        .font(.subheadline.weight(.semibold))
                                        .frame(maxWidth: .infinity)
                                        .padding(.vertical, 14)
                                        .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 16))
                                        .foregroundStyle(.white)
                                }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)

                            ConnectCard(title: "Advanced Fallback Host") {
                                TextField("192.168.77.1 or kinopub-pi.local", text: $model.manualWorkerHost)
                                    .textInputAutocapitalization(.never)
                                    .autocorrectionDisabled()
                                    .padding(.horizontal, 16)
                                    .padding(.vertical, 14)
                                    .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 16))
                                    .foregroundStyle(.white)

                                Button {
                                    Task {
                                        await model.useManualWorkerHost()
                                    }
                                } label: {
                                    Text("Connect To Fallback Host")
                                        .font(.headline)
                                        .frame(maxWidth: .infinity)
                                        .padding(.vertical, 14)
                                        .background(Color(red: 0.15, green: 0.70, blue: 0.48), in: RoundedRectangle(cornerRadius: 16))
                                        .foregroundStyle(.black)
                                }

                                Button(role: .destructive) {
                                    model.clearManualWorkerHost()
                                } label: {
                                    Text("Clear Fallback Host")
                                        .font(.subheadline.weight(.semibold))
                                        .frame(maxWidth: .infinity)
                                        .padding(.vertical, 14)
                                        .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 16))
                                }
                            }

                            ConnectCard(title: "Requirements") {
                                RequirementRow(text: "Power on the Raspberry Pi 5 and let its hotspot come up.")
                                RequirementRow(text: "Join the iPhone to the Wi-Fi network named Kinopub Pi or your renamed Pi hotspot.")
                                RequirementRow(text: "Allow Local Network access for the app when iOS asks.")
                                RequirementRow(text: "If Bonjour fails, use 192.168.77.1 as the fallback host.")
                                RequirementRow(text: "Playback starts from the Pi immediately and the phone saves a full offline copy in the background.")
                                RequirementRow(text: "Only completed phone downloads appear in the Offline tab.")
                                RequirementRow(text: "This build is for sideloading only.")
                            }

                            if let errorMessage = model.errorMessage {
                                ConnectCard(title: "Last Error", accentColor: .red) {
                                    Text(errorMessage)
                                        .font(.footnote)
                                        .foregroundStyle(.white.opacity(0.82))
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                            }
                        }
                        .frame(width: max(0, proxy.size.width - 40), alignment: .leading)
                        .padding(.horizontal, 20)
                        .padding(.bottom, 120)
                    }
                }
            }
            .toolbar(.hidden, for: .navigationBar)
        }
    }
}

private struct ConnectCard<Content: View>: View {
    let title: String
    var accentColor: Color = Color(red: 0.15, green: 0.70, blue: 0.48)
    @ViewBuilder let content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                Circle()
                    .fill(accentColor)
                    .frame(width: 10, height: 10)
                Text(title.uppercased())
                    .font(.caption.weight(.bold))
                    .tracking(1.2)
                    .foregroundStyle(.white.opacity(0.70))
            }

            content
        }
        .padding(18)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 26, style: .continuous)
                .fill(Color.white.opacity(0.08))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 26, style: .continuous)
                .stroke(Color.white.opacity(0.08), lineWidth: 1)
        )
    }
}

private struct ConnectFactRow: View {
    let label: String
    let value: String
    var accent: Bool = false

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 16) {
            Text(label)
                .font(.subheadline.weight(.medium))
                .foregroundStyle(.white.opacity(0.66))
            Spacer(minLength: 12)
            Text(value)
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(accent ? Color(red: 0.15, green: 0.82, blue: 0.56) : .white)
                .multilineTextAlignment(.trailing)
                .lineLimit(2)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

private struct RequirementRow: View {
    let text: String

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: "checkmark.circle.fill")
                .foregroundStyle(Color(red: 0.15, green: 0.70, blue: 0.48))
            Text(text)
                .font(.subheadline)
                .foregroundStyle(.white.opacity(0.84))
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

#Preview {
    ConnectView()
        .environmentObject(AppModel())
}
