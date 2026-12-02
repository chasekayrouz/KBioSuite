import SwiftUI

private struct LauncherUpdatesKey: FocusedValueKey {
    typealias Value = UpdateNotice
}

extension FocusedValues {
    var launcherUpdates: UpdateNotice? {
        get { self[LauncherUpdatesKey.self] }
        set { self[LauncherUpdatesKey.self] = newValue }
    }
}

struct UpdateCommands: Commands {
    @FocusedValue(\.launcherUpdates) private var updates

    var body: some Commands {
        CommandGroup(after: .appInfo) {
            if let updates {
                UpdateMenuItems(updates: updates)
            } else {
                Button("Check for Updates…") {}.disabled(true)
            }
        }
    }
}

private struct UpdateMenuItems: View {
    @ObservedObject var updates: UpdateNotice

    var body: some View {
        Button("Check for Updates…") { Task { await updates.check(manual: true) } }
            .disabled(updates.checkingManually)
        if updates.eligible {
            Toggle("Check for Updates Automatically", isOn: Binding(
                get: { updates.automatic }, set: { updates.setAutomatic($0) }))
        }
    }
}

struct UpdatePanel: View {
    @ObservedObject var updates: UpdateNotice
    @Environment(\.openURL) private var openURL

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Button("Check for Updates…") { Task { await updates.check(manual: true) } }
                    .disabled(updates.checkingManually)
                if updates.checkingManually {
                    ProgressView().controlSize(.small)
                    Text("Checking GitHub…").foregroundStyle(.secondary)
                }
            }
            if updates.introduction {
                VStack(alignment: .leading, spacing: 8) {
                    Text("Automatic update checks").font(.headline)
                    Text("After you choose OK, the launcher can check GitHub once a day. GitHub receives the app name, version, and your IP address. You can change this in the KBioSuite menu.")
                    HStack {
                        Button("OK") { updates.dismissIntroduction(allowAutomatic: true) }
                        Button("Turn Off") { updates.dismissIntroduction(allowAutomatic: false) }
                    }
                }.noticeStyle()
            }
            if let result = updates.result {
                VStack(alignment: .leading, spacing: 8) {
                    switch result {
                    case .available(let release):
                        Text("KBioSuite \(release.version) (build \(release.build)) is available.").font(.headline)
                        Text("You have KBioSuite \(updates.version). Open the release page to download the update.")
                        HStack {
                            Button("Open Release Page…") { openURL(release.page) }
                            Button("Skip This Build") { updates.skip(release) }
                            Button("Later") { updates.dismissResult() }
                        }
                    case .incompatible(let release):
                        Text("KBioSuite \(release.version) (build \(release.build)) requires macOS \(release.minimumSystem) or later.")
                        dismissButton
                    case .current:
                        Text("You’re up to date. GitHub lists no newer build than your copy of KBioSuite \(updates.version).")
                        dismissButton
                    case .malformed:
                        Text("Couldn’t check for updates. The GitHub release feed has an invalid format.")
                        dismissButton
                    case .failed:
                        Text("Couldn’t retrieve the GitHub release feed. Try again later.")
                        dismissButton
                    case .invalidBuild:
                        Text("Couldn’t check for updates. This copy is missing a valid version or build number.")
                        dismissButton
                    }
                }.noticeStyle()
            }
            if let warning = updates.settingsWarning {
                Text(warning).foregroundStyle(.secondary)
            }
        }
    }

    private var dismissButton: some View { Button("Dismiss") { updates.dismissResult() } }
}

private extension View {
    func noticeStyle() -> some View {
        self.padding(12).frame(maxWidth: .infinity, alignment: .leading)
            .background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
    }
}
