// Release-signature and scheduling checks adapted from SeqDeck and KmzSuite.
// Copyright (c) 2026 Chase Kayrouz. Distributed under the MIT license in LICENSE.
import Darwin
import Foundation
import Security
import SwiftUI

enum UpdateEligibility {
    static let identifier = "org.kbiosuite.launcher"
    static let requirement = #"""
    identifier "org.kbiosuite.launcher" and anchor apple generic
    and certificate 1[field.1.2.840.113635.100.6.2.6] exists
    and certificate leaf[field.1.2.840.113635.100.6.1.13] exists
    and certificate leaf[subject.OU] = "W2JKN2XJC7" and info[KBioSuiteReleaseChannel] = "public"
    """#

    static func allows(bundleID: String?, channel: String?, arguments: [String], environment: [String: String],
                       verifySignature: () -> Bool = signedRelease) -> Bool {
        bundleID == identifier && channel == "public"
            && !arguments.contains { $0.hasPrefix("--smoke") || $0.hasPrefix("--kbiosuite") }
            && environment["XCTestConfigurationFilePath"] == nil && environment["XCTestBundlePath"] == nil
            && environment["XCODE_RUNNING_FOR_PREVIEWS"] != "1" && verifySignature()
    }

    private static func signedRelease() -> Bool {
        var code: SecCode?, rule: SecRequirement?
        let flags = SecCSFlags()
        guard SecCodeCopySelf(flags, &code) == errSecSuccess, let code,
              SecRequirementCreateWithString(requirement as CFString, flags, &rule) == errSecSuccess,
              let rule else { return false }
        return SecCodeCheckValidity(code, .noNetworkAccess, rule) == errSecSuccess
    }
}

struct UpdatePreferences: Codable, Equatable {
    var automatic = true
    var acknowledged = false
    var lastAttempt: Date?
    var skippedBuild: Int?
}

/// A dedicated file keeps update settings out of shared defaults domains. Readers see a whole
/// old or new plist. Every writer locks a stable sibling file and reads again before changing it.
struct UpdatePreferenceStore {
    let directory: URL
    private var file: URL { directory.appending(path: "updates.plist") }

    func read() throws -> UpdatePreferences {
        do {
            return try PropertyListDecoder().decode(UpdatePreferences.self, from: Data(contentsOf: file))
        } catch let error as CocoaError where error.code == .fileReadNoSuchFile {
            return UpdatePreferences()
        }
    }

    func change(_ edit: (inout UpdatePreferences) -> Void) throws -> UpdatePreferences {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let fd = open(directory.appending(path: "updates.lock").path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        defer { close(fd) }
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        var settings = try read()
        let previous = settings
        edit(&settings)
        if settings != previous { try PropertyListEncoder().encode(settings).write(to: file, options: .atomic) }
        return settings
    }
}

@MainActor
final class UpdateNotice: ObservableObject {
    enum Result: Equatable {
        case available(UpdateRelease), incompatible(UpdateRelease), current, failed, malformed, invalidBuild
    }
    static let interval: TimeInterval = 24 * 60 * 60
    let eligible: Bool
    let version: String
    let build: Int?
    private let store: UpdatePreferenceStore?
    private let fetcher: any UpdateFetching
    private let now: () -> Date
    private let system: OperatingSystemVersion
    private let sleep: @MainActor (TimeInterval) async throws -> Void
    private var launcherReady = false
    private var timer: Task<Void, Never>?
    private var request: Task<Data, Error>?
    private var manualRequested = false
    @Published private var settings: UpdatePreferences
    @Published private(set) var settingsWarning: String?
    @Published private(set) var checkingManually = false
    @Published private(set) var result: Result?
    var automatic: Bool { eligible && settings.automatic && settingsWarning == nil }
    var introduction: Bool { automatic && !settings.acknowledged }

    static func live() -> UpdateNotice {
        let bundle = Bundle.main
        let eligible = UpdateEligibility.allows(bundleID: bundle.bundleIdentifier,
            channel: bundle.object(forInfoDictionaryKey: "KBioSuiteReleaseChannel") as? String,
            arguments: CommandLine.arguments, environment: ProcessInfo.processInfo.environment)
        return UpdateNotice(releaseStore: eligible ? UpdatePreferenceStore(
            directory: URL.applicationSupportDirectory.appending(path: "KBioSuite/Launcher")) : nil,
            version: bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "",
            build: bundle.object(forInfoDictionaryKey: "CFBundleVersion") as? String)
    }

    init(releaseStore: UpdatePreferenceStore?, version: String, build: String?,
         fetcher: any UpdateFetching = AppcastFetcher(), now: @escaping () -> Date = Date.init,
         system: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion,
         sleep: @escaping @MainActor (TimeInterval) async throws -> Void = { try await Task.sleep(for: .seconds($0)) }) {
        self.eligible = releaseStore != nil
        self.store = releaseStore
        self.version = version
        self.build = build.flatMap(UpdateRelease.number)
        self.fetcher = fetcher
        self.now = now
        self.system = system
        self.sleep = sleep
        do {
            settings = try releaseStore?.read() ?? UpdatePreferences(automatic: false)
        } catch {
            settings = UpdatePreferences(automatic: false)
            settingsWarning = "Couldn’t read update preferences. Automatic checks are off for this session."
        }
    }

    deinit { timer?.cancel(); request?.cancel() }

    func setLauncherReady(_ ready: Bool) {
        guard launcherReady != ready else { return }
        launcherReady = ready
        schedule()
    }

    private func editSettings(_ edit: (inout UpdatePreferences) -> Void) {
        do {
            if let store { settings = try store.change(edit) }
            else { edit(&settings) }
        } catch {
            // Respect an opt-out in this process even when the volume cannot save it.
            edit(&settings)
            settings.automatic = false
            settingsWarning = "Couldn’t save update preferences. Automatic checks are off for this session."
        }
    }

    func dismissIntroduction(allowAutomatic: Bool) {
        guard introduction else { return }
        editSettings {
            $0.acknowledged = true
            if !allowAutomatic { $0.automatic = false }
        }
        schedule()
    }

    func setAutomatic(_ enabled: Bool) {
        guard eligible else { return }
        settingsWarning = nil
        editSettings { $0.automatic = enabled }
        if !automatic && !manualRequested {
            request?.cancel()
            request = nil
        }
        schedule()
    }

    func skip(_ release: UpdateRelease) {
        editSettings { $0.skippedBuild = release.build }
        result = nil
    }

    func dismissResult() { result = nil }

    private var automaticAllowed: Bool { launcherReady && automatic && settings.acknowledged }

    private func schedule() {
        timer?.cancel()
        guard automaticAllowed else { return }
        timer = Task { [weak self, sleep] in
            var delay: TimeInterval = 5
            while !Task.isCancelled {
                do { try await sleep(delay) } catch { return }
                guard let self, !Task.isCancelled, self.automaticAllowed else { return }
                await self.check(manual: false)
                // Retry a busy preference lock after a minute. Successful reservations cover a rolling day.
                delay = max(60, min(Self.interval, self.settings.lastAttempt?.addingTimeInterval(Self.interval)
                    .timeIntervalSince(self.now()) ?? 0))
            }
        }
    }

    private func reserveRequest(manual: Bool) -> Bool {
        guard let store else { return manual }
        let date = now()
        var reserved = false
        do {
            settings = try store.change { latest in
                if !manual {
                    guard latest.automatic, latest.acknowledged else { return }
                    if let last = latest.lastAttempt {
                        if last > date { latest.lastAttempt = date; return }
                        guard date.timeIntervalSince(last) >= Self.interval else { return }
                    }
                }
                latest.lastAttempt = date
                reserved = true
            }
            return reserved
        } catch {
            // Only an explicit check may proceed without a durable reservation.
            return manual
        }
    }

    func check(manual: Bool) async {
        guard launcherReady, manual || automaticAllowed else { return }
        if manual { result = nil }
        if request != nil {
            if manual { manualRequested = true; checkingManually = true }
            return
        }
        guard let build, build > 0, UpdateRelease.components(version) != nil else {
            if manual { result = .invalidBuild }
            return
        }
        guard reserveRequest(manual: manual) else { return }
        let check = Task { [fetcher, version] in
            try Task.checkCancellation()
            return try await fetcher.fetch(version: version)
        }
        request = check
        manualRequested = manual
        checkingManually = manual
        defer {
            if request == check {
                request = nil
                manualRequested = false
                checkingManually = false
            }
        }
        do {
            let data = try await check.value
            guard request == check else { return }
            let release = try UpdateRelease.parse(data)
            if !manualRequested {
                guard automaticAllowed, let latest = try store?.read(), latest.automatic, latest.acknowledged,
                      latest.skippedBuild != release.build else { return }
            }
            if release.build <= build {
                if manualRequested { result = .current }
            } else if !release.supports(system) {
                if manualRequested { result = .incompatible(release) }
            } else {
                result = .available(release)
            }
        } catch {
            if request == check && manualRequested { result = error is UpdateRelease.InvalidFeed ? .malformed : .failed }
        }
    }
}
