// Command-line fixture for the launcher's update policy. It never starts NSApplication.
import Foundation
import Security

private struct FixtureError: Error, CustomStringConvertible {
    let description: String
    init(_ message: String) { description = message }
}

private func require(_ condition: Bool, _ message: String, line: Int = #line) throws {
    if !condition { throw FixtureError("line \(line): \(message)") }
}

private actor StubFeed: UpdateFetching {
    var data: Data?
    var calls = 0
    init(_ data: Data?) { self.data = data }
    func set(_ value: Data?) { data = value }
    func fetch(version: String) throws -> Data {
        calls += 1
        guard let data else { throw URLError(.cannotConnectToHost) }
        return data
    }
}

private actor HeldFeed: UpdateFetching {
    private var continuation: CheckedContinuation<Data, Never>?
    private var observers: [CheckedContinuation<Void, Never>] = []
    func fetch(version: String) async -> Data {
        await withCheckedContinuation { continuation in
            self.continuation = continuation
            for observer in observers { observer.resume() }
            observers.removeAll()
        }
    }
    func waitForRequest() async {
        if continuation == nil { await withCheckedContinuation { observers.append($0) } }
    }
    func finish(_ data: Data) { continuation?.resume(returning: data); continuation = nil }
}

@main
private struct Harness {
    static let mac = OperatingSystemVersion(majorVersion: 26, minorVersion: 1, patchVersion: 0)
    static let instant = Date(timeIntervalSince1970: 1_900_000_000)

    @MainActor static func main() async {
        do { try await run() } catch {
            FileHandle.standardError.write(Data("Fixture failed: \(error)\n".utf8))
            exit(1)
        }
    }

    @MainActor static func run() async throws {
        let args = Array(CommandLine.arguments.dropFirst())
        switch args[0] {
        case "eligibility": try testEligibility()
        case "transport": try testTransport()
        case "parse":
            let release = try UpdateRelease.parse(Data(contentsOf: URL(fileURLWithPath: args[1])))
            print(release.build, release.version, release.minimumSystem, release.page.absoluteString)
        case "reject":
            for path in args.dropFirst() {
                let data = try Data(contentsOf: URL(fileURLWithPath: path))
                do { _ = try UpdateRelease.parse(data); throw FixtureError("accepted \(path)") }
                catch is UpdateRelease.InvalidFeed {}
            }
        case "model", "timer", "cancellation", "joining", "busy", "damaged", "worker", "init-race":
            let store = UpdatePreferenceStore(directory: URL(fileURLWithPath: args[1], isDirectory: true))
            let data = try Data(contentsOf: URL(fileURLWithPath: args[2]))
            switch args[0] {
            case "model": try await testModel(store, data)
            case "timer": try await testTimer(store, data)
            case "joining": try await testJoining(store, data)
            case "cancellation": try await testCancellation(store, data)
            case "damaged":
                let stub = StubFeed(data)
                let updates = make(store, stub)
                updates.setLauncherReady(true)
                await updates.check(manual: false)
                try require(await stub.calls == 0 && !updates.automatic && updates.settingsWarning != nil,
                            "damaged preferences fail closed")
                // An unrelated process repairs the file. A manual check cannot disarm the session opt-out.
                try FileManager.default.removeItem(at: store.directory.appending(path: "updates.plist"))
                await updates.check(manual: true)
                try require(await stub.calls == 1 && !updates.automatic, "manual response leaves checks off")
                updates.skip(try UpdateRelease.parse(data))
                try require(!updates.automatic, "skip keeps session opt-out")
                updates.setAutomatic(true)
                try require(updates.introduction && updates.settingsWarning == nil, "explicit toggle retries saving")
            case "busy":
                let stub = StubFeed(data)
                let updates = make(store, stub)
                updates.setLauncherReady(true)
                await updates.check(manual: false)
                try require(await stub.calls == 0, "no automatic check without lock")
                await updates.check(manual: true)
                try require(await stub.calls == 1 && updates.result == .available(try UpdateRelease.parse(data)),
                            "manual check can proceed without preference lock")
            case "init-race": _ = try store.change { $0.acknowledged = true }
            default:
                let stub = StubFeed(data)
                let updates = make(store, stub)
                updates.setLauncherReady(true)
                FileManager.default.createFile(atPath: args[3], contents: nil)
                while !FileManager.default.fileExists(atPath: args[4]) { try await Task.sleep(for: .milliseconds(5)) }
                await updates.check(manual: false)
                print(await stub.calls)
            }
        case "fetch":
            let fetcher = AppcastFetcher(loopback: URL(string: args[1])!)
            do {
                let data = try await fetcher.fetch(version: "1.2.3")
                print("bytes", data.count)
            } catch is UpdateRelease.InvalidFeed { print("invalid") }
            catch { print("failed") }
        default: throw FixtureError("unknown fixture command")
        }
    }

    static func testEligibility() throws {
        let id = UpdateEligibility.identifier
        func eligible(_ bundle: String? = id, _ channel: String? = "public", _ args: [String] = [],
                      _ env: [String: String] = [:], _ signed: Bool = true) -> Bool {
            UpdateEligibility.allows(bundleID: bundle, channel: channel, arguments: args, environment: env,
                                     verifySignature: { signed })
        }
        try require(eligible(), "marked, signed production launcher")
        for bundle in [nil, id + ".test", "org.kbiosuite.Kblast"] { try require(!eligible(bundle), "wrong ID") }
        for channel in [nil, "", "developer", "Public"] { try require(!eligible(id, channel), "wrong channel") }
        for flag in ["--smoke", "--smoke-idle", "--smoke-dir=/tmp/sample", "--kbiosuite", "--kbiosuite-network-check"] {
            try require(!eligible(id, "public", ["binary", flag]), "acceptance flag")
        }
        for env in [["XCODE_RUNNING_FOR_PREVIEWS": "1"], ["XCTestConfigurationFilePath": "/example"]] {
            try require(!eligible(id, "public", [], env), "test host")
        }
        try require(!eligible(id, "public", [], [:], false), "wrong signature")
        var rule: SecRequirement?
        try require(SecRequirementCreateWithString(UpdateEligibility.requirement as CFString,
                    SecCSFlags(), &rule) == errSecSuccess && rule != nil, "valid Security requirement")
        try require(!UpdateEligibility.allows(bundleID: id, channel: "public", arguments: [], environment: [:]),
                    "actual ad hoc executable denied")
    }

    static func testTransport() throws {
        try require(UpdateRelease.feedURL.absoluteString ==
            "https://github.com/chasekayrouz/KBioSuite/releases/latest/download/appcast.xml", "fixed feed")
        let config = AppcastFetcher.configuration()
        try require(config.httpCookieStorage == nil && !config.httpShouldSetCookies
                    && config.urlCredentialStorage == nil && config.urlCache == nil, "private configuration")
        let redirect = AppcastRedirects(version: "1.2.3")
        let initial = AppcastFetcher.request(UpdateRelease.feedURL, version: "1.2.3")
        let headers = ["User-Agent": "KBioSuite/1.2.3", "Accept": "application/xml",
                       "Accept-Encoding": "identity", "Accept-Language": "*"]
        try require(initial.allHTTPHeaderFields == headers && !initial.httpShouldHandleCookies, "initial headers")
        for url in ["https://github.com/a", "https://release-assets.githubusercontent.com:443/a?sig=x"] {
            let next = redirect.redirected(to: URL(string: url))
            try require(next?.allHTTPHeaderFields == headers && next?.httpShouldHandleCookies == false, "redirect headers")
        }
        for url in ["http://github.com/a", "https://github.com:80/a", "https://github.com:444/a",
                    "https://github.com:/a", "https://%67ithub.com/a", "https://github.com.evil.example/a",
                    "https://objects.githubusercontent.com/a", "https://evil.example/a",
                    "https://a@github.com/a", "https://github.com/a#fragment"] {
            try require(redirect.redirected(to: URL(string: url)) == nil, "unsafe redirect \(url)")
        }
        var authenticated = URLComponents(url: UpdateRelease.feedURL, resolvingAgainstBaseURL: false)!
        authenticated.user = "test-user"
        authenticated.password = "fixture"
        try require(redirect.redirected(to: authenticated.url) == nil, "redirect with credentials")
        try require(AppcastRedirects.disposition(for: NSURLAuthenticationMethodServerTrust) == .performDefaultHandling,
                    "system TLS trust")
        for method in [NSURLAuthenticationMethodDefault, NSURLAuthenticationMethodHTTPBasic,
                       NSURLAuthenticationMethodClientCertificate, NSURLAuthenticationMethodNTLM] {
            try require(AppcastRedirects.disposition(for: method) == .cancelAuthenticationChallenge, "no credentials")
        }
    }

    @MainActor static func make(_ store: UpdatePreferenceStore?, _ fetcher: any UpdateFetching,
                                build: String? = "9", now: @escaping () -> Date = { instant }) -> UpdateNotice {
        UpdateNotice(releaseStore: store, version: "1.0.0", build: build, fetcher: fetcher, now: now, system: mac,
                     sleep: { _ in try await Task.sleep(for: .seconds(3600)) })
    }

    @MainActor static func testModel(_ store: UpdatePreferenceStore, _ data: Data) async throws {
        let release = try UpdateRelease.parse(data)
        var date = instant
        let feed = StubFeed(data)
        func launch(_ build: String = "9") -> UpdateNotice { make(store, feed, build: build, now: { date }) }
        let first = launch()
        await first.check(manual: true)
        await first.check(manual: false)
        try require(await feed.calls == 0 && first.introduction && first.automatic, "construction is inert")
        first.setLauncherReady(true)
        await first.check(manual: false)
        first.setLauncherReady(false)
        try require(!FileManager.default.fileExists(atPath: store.directory.path), "appearance writes nothing")
        let reopened = launch()
        reopened.setLauncherReady(true)
        await reopened.check(manual: false)
        try require(await feed.calls == 0 && reopened.introduction, "reopen does not acknowledge")
        await reopened.check(manual: true)
        try require(await feed.calls == 1 && reopened.result == .available(release) && reopened.introduction,
                    "manual check works even before explicit dismissal")
        reopened.dismissResult()
        reopened.setAutomatic(false)
        reopened.setAutomatic(true)
        try require(reopened.introduction, "toggling alone never acknowledges")
        reopened.dismissIntroduction(allowAutomatic: false)
        try require(!launch().automatic && !launch().introduction, "Turn Off persists")
        reopened.setAutomatic(true)
        try require(!launch().introduction, "explicit dismissal persists")
        let daily = launch()
        daily.setLauncherReady(true)
        await daily.check(manual: false)
        try require(await feed.calls == 1, "recent manual check satisfies daily interval")
        date.addTimeInterval(UpdateNotice.interval)
        await feed.set(nil)
        await daily.check(manual: false)
        try require(await feed.calls == 2 && daily.result == nil, "automatic failures stay quiet")
        let retry = launch()
        retry.setLauncherReady(true)
        date.addTimeInterval(UpdateNotice.interval - 1)
        await retry.check(manual: false)
        try require(await feed.calls == 2, "failed attempt reserved across relaunch")
        date.addTimeInterval(1)
        await feed.set(data)
        await retry.check(manual: false)
        try require(await feed.calls == 3 && retry.result == .available(release), "retry at rolling day")
        retry.skip(release)
        let skipped = launch()
        skipped.setLauncherReady(true)
        date.addTimeInterval(UpdateNotice.interval)
        await skipped.check(manual: false)
        try require(await feed.calls == 4 && skipped.result == nil, "persistent skip suppresses automatic notice")
        await skipped.check(manual: true)
        try require(skipped.result == .available(release), "manual check overrides skip")
        skipped.dismissResult()
        try require(skipped.result == nil, "Later dismisses")
        for build in [String(release.build), String(release.build + 1)] {
            let current = launch(build)
            current.setLauncherReady(true)
            await current.check(manual: true)
            try require(current.result == .current, "equal/older remote is current")
        }
        let otherSystem = String(decoding: data, as: UTF8.self).replacingOccurrences(of: ">26.1<", with: ">26.1.1<")
        let incompatible = try UpdateRelease.parse(Data(otherSystem.utf8))
        await feed.set(Data(otherSystem.utf8))
        await skipped.check(manual: true)
        try require(skipped.result == .incompatible(incompatible), "manual incompatible distinguishable")
        await feed.set(nil)
        await skipped.check(manual: true)
        try require(skipped.result == .failed, "manual failure")
        await feed.set(Data("<broken".utf8))
        await skipped.check(manual: true)
        try require(skipped.result == .malformed, "manual malformed")
        for build in ["0", "-1", "1.0.0"] {
            let broken = launch(build)
            broken.setLauncherReady(true)
            let count = await feed.calls
            await broken.check(manual: true)
            try require(await feed.calls == count && broken.result == .invalidBuild, "invalid local metadata")
        }
        _ = try store.change { $0.lastAttempt = date.addingTimeInterval(100 * UpdateNotice.interval) }
        await skipped.check(manual: false)
        try require(try store.read().lastAttempt == date, "clock rollback rebased once under lock")
        let past = try store.read()
        let manualOnly = make(nil, feed)
        manualOnly.setLauncherReady(true)
        manualOnly.setAutomatic(true)
        let count = await feed.calls
        await manualOnly.check(manual: false)
        try require(await feed.calls == count && !manualOnly.automatic && !manualOnly.introduction, "manual only")
        await feed.set(data)
        await manualOnly.check(manual: true)
        try require(manualOnly.result == .available(release), "ineligible explicit check")
        manualOnly.skip(release)
        try require(try store.read() == past, "no release settings touched")
        skipped.setAutomatic(false)
        let stale = launch()
        stale.setAutomatic(true)
        _ = try store.change { $0.automatic = false; $0.lastAttempt = nil }
        stale.setLauncherReady(true)
        let previousCalls = await feed.calls
        await stale.check(manual: false)
        try require(await feed.calls == previousCalls && !stale.automatic, "lock re-reads other process opt-out")
    }

    @MainActor static func testTimer(_ store: UpdatePreferenceStore, _ data: Data) async throws {
        let feed = HeldFeed()
        let (delays, continuation) = AsyncStream<TimeInterval>.makeStream()
        var ticks = delays.makeAsyncIterator()
        var first = true
        let updates = UpdateNotice(releaseStore: store, version: "1.0.0", build: "9", fetcher: feed,
                                   now: { instant }, system: mac, sleep: { delay in
            continuation.yield(delay)
            if first { first = false } else { try await Task.sleep(for: .seconds(3600)) }
        })
        updates.setLauncherReady(true)
        try require(first && updates.introduction, "timer waits for disclosure")
        updates.dismissIntroduction(allowAutomatic: true)
        await feed.waitForRequest()
        try require(await ticks.next() == 5 && !updates.checkingManually, "timer starts once after OK")
        await feed.finish(data)
        try require(await ticks.next() == UpdateNotice.interval, "next scheduled wake is a full day later")
        try require(updates.result == .available(try UpdateRelease.parse(data)), "scheduled reply displayed")
        updates.setLauncherReady(false)
    }

    @MainActor static func testCancellation(_ store: UpdatePreferenceStore, _ data: Data) async throws {
        _ = try store.change { $0.acknowledged = true }
        let feed = HeldFeed()
        let updates = make(store, feed)
        updates.setLauncherReady(true)
        let automatic = Task { await updates.check(manual: false) }
        await feed.waitForRequest()
        updates.setAutomatic(false)
        updates.setAutomatic(true)
        await feed.finish(data)
        await automatic.value
        try require(updates.result == nil, "old automatic response discarded after opt out")
        try require(try store.read().lastAttempt == instant, "attempt stays recorded")
    }

    @MainActor static func testJoining(_ store: UpdatePreferenceStore, _ data: Data) async throws {
        _ = try store.change { $0.acknowledged = true; $0.skippedBuild = 10 }
        let feed = HeldFeed()
        let updates = make(store, feed)
        updates.setLauncherReady(true)
        let automatic = Task { await updates.check(manual: false) }
        await feed.waitForRequest()
        await updates.check(manual: true)
        try require(updates.checkingManually, "manual request joins active check")
        updates.setAutomatic(false)
        await feed.finish(data)
        await automatic.value
        try require(updates.result == .available(try UpdateRelease.parse(data)) && !updates.checkingManually,
                    "joined manual result remains available across disabling automatic")
    }
}
