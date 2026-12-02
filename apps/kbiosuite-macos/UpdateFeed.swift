// Update feed and transport adapted from SeqDeck and KmzSuite.
// Copyright (c) 2026 Chase Kayrouz. Distributed under the MIT license in LICENSE.
import Foundation

struct UpdateRelease: Equatable {
    static let releases = "https://github.com/chasekayrouz/KBioSuite/releases"
    static let feedURL = URL(string: releases + "/latest/download/appcast.xml")!
    static let byteLimit = 32 * 1024
    let build: Int
    let version: String
    let minimumSystem: String
    let minimumComponents: [Int]
    var page: URL { URL(string: Self.releases + "/tag/v" + version)! }

    enum InvalidFeed: Error { case invalid }

    static func number(_ text: String) -> Int? {
        guard (1...19).contains(text.utf8.count), text == "0" || !text.hasPrefix("0"),
              text.utf8.allSatisfy({ (48...57).contains($0) }) else { return nil }
        return Int(text)
    }

    static func components(_ text: String, minimumCount: Int = 3) -> [Int]? {
        let parts = text.components(separatedBy: ".")
        guard (minimumCount...3).contains(parts.count) else { return nil }
        let numbers = parts.compactMap(number)
        guard numbers.count == parts.count else { return nil }
        return numbers + Array(repeating: 0, count: 3 - numbers.count)
    }

    func supports(_ mac: OperatingSystemVersion) -> Bool {
        ![mac.majorVersion, mac.minorVersion, mac.patchVersion].lexicographicallyPrecedes(minimumComponents)
    }

    static func parse(_ data: Data) throws -> UpdateRelease {
        // Only the publisher's plain UTF-8 RSS subset is supported. Reject declarations
        // (including DTDs) before giving any bytes to the XML parser.
        guard data.count <= byteLimit, let xml = String(data: data, encoding: .utf8),
              !xml.contains("\0"), !xml.contains("<!"),
              xml.range(of: #"<\?xml\s+[^?]*\bencoding\s*=\s*['"](?!utf-8['"])"#,
                        options: [.regularExpression, .caseInsensitive]) == nil else { throw InvalidFeed.invalid }
        let reader = AppcastReader()
        let parser = XMLParser(data: data)
        parser.delegate = reader
        parser.shouldProcessNamespaces = true
        parser.shouldResolveExternalEntities = false
        parser.externalEntityResolvingPolicy = .never
        guard parser.parse(), parser.parserError == nil, reader.complete,
              let build = reader.item["version"].flatMap(number), build > 0,
              let version = reader.item["shortVersionString"], components(version) != nil,
              let system = reader.item["minimumSystemVersion"],
              let minimum = components(system, minimumCount: 1),
              reader.item["link"] == releases + "/tag/v" + version else { throw InvalidFeed.invalid }
        return UpdateRelease(build: build, version: version, minimumSystem: system, minimumComponents: minimum)
    }
}

private final class AppcastReader: NSObject, XMLParserDelegate {
    private let sparkle = "http://www.andymatuschak.org/xml-namespaces/sparkle"
    private var path: [String] = []
    private var roots = 0, channels = 0, items = 0
    private var channel = [String: String]()
    private(set) var item = [String: String]()
    private var text = ""
    var complete: Bool { path.isEmpty && roots == 1 && channels == 1 && items == 1 }

    func parser(_ parser: XMLParser, didStartElement name: String, namespaceURI ns: String?,
                qualifiedName: String?, attributes: [String: String]) {
        let plain = (ns ?? "").isEmpty
        let allowed: Bool
        switch path {
        case []:
            roots += 1
            allowed = roots == 1 && plain && name == "rss" && attributes == ["version": "2.0"]
        case ["rss"]:
            channels += 1
            allowed = channels == 1 && plain && name == "channel" && attributes.isEmpty
        case ["rss", "channel"] where name == "item":
            items += 1
            allowed = items == 1 && plain && attributes.isEmpty
        case ["rss", "channel"]:
            allowed = plain && ["title", "description", "link"].contains(name)
                && channel[name] == nil && attributes.isEmpty
        case ["rss", "channel", "item"]:
            let field = plain && ["title", "link"].contains(name)
                || ns == sparkle && ["version", "shortVersionString", "minimumSystemVersion"].contains(name)
            allowed = field && item[name] == nil && attributes.isEmpty
        default:
            allowed = false
        }
        guard allowed else { parser.abortParsing(); return }
        path.append(name)
        text = ""
    }

    func parser(_ parser: XMLParser, foundCharacters string: String) {
        if path.count == 4 || (path.count == 3 && path.last != "item") { text += string }
        else if !string.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { parser.abortParsing() }
    }

    func parser(_ parser: XMLParser, didEndElement name: String, namespaceURI: String?, qualifiedName: String?) {
        guard path.last == name else { parser.abortParsing(); return }
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if path.count == 4 { item[name] = value }
        if path.count == 3 && name != "item" {
            guard name != "link" || value == UpdateRelease.releases else { parser.abortParsing(); return }
            channel[name] = value
        }
        path.removeLast()
        text = ""
    }

    func parser(_ parser: XMLParser, foundProcessingInstructionWithTarget target: String, data: String?) {
        parser.abortParsing()
    }
}

protocol UpdateFetching: Sendable {
    func fetch(version: String) async throws -> Data
}

struct AppcastFetcher: UpdateFetching {
    private let url: URL
    init() { url = UpdateRelease.feedURL }

    #if UPDATE_NOTICE_TESTS
    init(loopback: URL) {
        precondition(loopback.scheme == "http" && loopback.host == "127.0.0.1")
        url = loopback
    }
    #endif

    static func request(_ url: URL, version: String) -> URLRequest {
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
        request.httpShouldHandleCookies = false
        request.allHTTPHeaderFields = ["User-Agent": "KBioSuite/\(version)", "Accept": "application/xml",
                                       "Accept-Language": "*", "Accept-Encoding": "identity"]
        return request
    }

    static func configuration() -> URLSessionConfiguration {
        let config = URLSessionConfiguration.ephemeral
        config.httpCookieStorage = nil
        config.httpShouldSetCookies = false
        config.urlCredentialStorage = nil
        config.urlCache = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.timeoutIntervalForResource = 15
        return config
    }

    func fetch(version: String) async throws -> Data {
        guard UpdateRelease.components(version) != nil else { throw URLError(.badURL) }
        let session = URLSession(configuration: Self.configuration(), delegate: AppcastRedirects(version: version),
                                 delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let (bytes, response) = try await session.bytes(for: Self.request(url, version: version))
        guard let http = response as? HTTPURLResponse, http.statusCode == 200 else { throw URLError(.badServerResponse) }
        guard response.expectedContentLength <= UpdateRelease.byteLimit else { throw UpdateRelease.InvalidFeed.invalid }
        var data = Data()
        for try await byte in bytes {
            guard data.count < UpdateRelease.byteLimit else { throw UpdateRelease.InvalidFeed.invalid }
            data.append(byte)
        }
        return data
    }
}

final class AppcastRedirects: NSObject, URLSessionTaskDelegate {
    let version: String
    init(version: String) { self.version = version }

    func redirected(to url: URL?, startingAt origin: URL? = nil) -> URLRequest? {
        #if UPDATE_NOTICE_TESTS
        // The native wire fixture exercises CFNetwork's redirect path entirely on loopback.
        if let origin, origin.scheme == "http", origin.host == "127.0.0.1" {
            guard let url, url.scheme == "http", url.host == origin.host, url.port == origin.port,
                  url.user == nil, url.password == nil else { return nil }
            return AppcastFetcher.request(url, version: version)
        }
        #endif
        guard let url, url.scheme?.lowercased() == "https", url.fragment == nil,
              let schemeEnd = url.absoluteString.range(of: "://") else { return nil }
        // Compare the complete authority. URL.port can return nil for an invalid/empty port,
        // and URL.host may decode escape sequences that are outside this allowlist.
        let authority = url.absoluteString[schemeEnd.upperBound...].prefix { !"/?#".contains($0) }.lowercased()
        guard ["github.com", "github.com:443", "release-assets.githubusercontent.com",
               "release-assets.githubusercontent.com:443"].contains(authority) else { return nil }
        return AppcastFetcher.request(url, version: version)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(redirected(to: request.url, startingAt: task.originalRequest?.url))
    }

    static func disposition(for method: String) -> URLSession.AuthChallengeDisposition {
        method == NSURLAuthenticationMethodServerTrust ? .performDefaultHandling : .cancelAuthenticationChallenge
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        completionHandler(Self.disposition(for: challenge.protectionSpace.authenticationMethod), nil)
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        completionHandler(Self.disposition(for: challenge.protectionSpace.authenticationMethod), nil)
    }
}
