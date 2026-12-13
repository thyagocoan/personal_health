import Foundation
import Security
import SwiftUI
#if canImport(FoundationModels)
import FoundationModels
#endif

struct HealthOverview: Decodable {
    let schemaVersion: Int
    let lastUpload: String?
    let trend: [HealthDay]
    let latest: [String: HealthReading]
    let body: HealthBody
    let workoutCount: Int
}

struct HealthDay: Decodable, Identifiable {
    var id: String { day }
    let day: String
    let steps: Double?
    let sleepHours: Double?
    let activeEnergyKcal: Double?
    let basalEnergyKcal: Double?
    let exerciseMinutes: Double?
    let distanceKm: Double?
}

struct HealthReading: Decodable {
    let start: String
    let value: Double
    let unit: String
}

struct HealthBody: Decodable {
    let weightKg: Double?
    let heightM: Double?
    let bmi: Double?
}

@MainActor
final class HealthModel: ObservableObject {
    @Published private(set) var overview: HealthOverview? = HealthModel.demo
    @Published var serverAddress = "" {
        didSet {
            if serverAddress != oldValue { accessToken = "" }
        }
    }
    @Published var accessToken = ""
    @Published private(set) var isLoading = false
    @Published private(set) var connectionMessage: String?
    @Published private(set) var connectionStored = false
    @Published private(set) var isDemo = true
    @Published private(set) var insight: String?
    @Published private(set) var insightMessage: String?
    @Published private(set) var isGeneratingInsight = false
    private var dataRevision = 0
    private var restored = false
    private var activeConnection: SavedConnection?

    func restoreConnection() async {
        guard !restored else { return }
        restored = true
        guard let saved = SavedConnection.load() else { return }
        serverAddress = saved.address
        activeConnection = saved
        connectionStored = true
        await refresh()
    }

    func showDemo() {
        guard !isLoading else { return }
        overview = Self.demo
        isDemo = true
        accessToken = ""
        activeConnection = nil
        connectionStored = !SavedConnection.clear()
        connectionMessage = connectionStored ? "Couldn't remove the saved connection from this device." : nil
        clearInsight()
    }

    func disconnect() {
        guard !isLoading else { return }
        showDemo()
        serverAddress = ""
    }

    func connect() async {
        guard !isLoading else { return }
        let address = serverAddress.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.overviewURL(from: address) != nil else {
            connectionMessage = "Enter your server's HTTPS address, including its port if needed."
            return
        }
        let token = accessToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard token.range(of: "^[A-Za-z0-9_-]{43,128}$", options: .regularExpression) != nil else {
            connectionMessage = "Enter your dedicated app read token."
            return
        }
        await load(SavedConnection(address: address, token: token), saveConnection: true)
    }

    func refresh() async {
        guard let activeConnection else { return }
        await load(activeConnection, saveConnection: false)
    }

    private func load(_ connection: SavedConnection, saveConnection: Bool) async {
        guard !isLoading, let url = Self.overviewURL(from: connection.address) else { return }
        isLoading = true
        connectionMessage = nil
        defer { isLoading = false }

        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 12)
        request.setValue("Bearer \(connection.token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        let config = URLSessionConfiguration.ephemeral
        config.httpShouldSetCookies = false
        config.urlCredentialStorage = nil
        let session = URLSession(configuration: config)
        defer { session.finishTasksAndInvalidate() }

        do {
            let (data, response) = try await session.data(for: request, delegate: NoRedirects())
            guard let http = response as? HTTPURLResponse else {
                connectionMessage = "The server returned an unexpected response."
                return
            }
            switch http.statusCode {
            case 200: break
            case 401, 403:
                connectionMessage = "The server denied access. Check the app read token."
                return
            case 404:
                connectionMessage = "This server doesn't have the Personal Health app API."
                return
            default:
                connectionMessage = "The server returned HTTP \(http.statusCode)."
                return
            }
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            let result = try decoder.decode(HealthOverview.self, from: data)
            guard result.schemaVersion == 1 else {
                connectionMessage = "This server uses an unsupported API version."
                return
            }
            overview = result
            clearInsight()
            isDemo = false
            activeConnection = connection
            connectionMessage = "Connected to Personal Health."
            if saveConnection {
                accessToken = ""
                let saved = connection.store()
                connectionStored = saved || SavedConnection.load() != nil
                if !saved {
                    connectionMessage = "Connected for this session. The device couldn't save the connection."
                }
            }
        } catch is DecodingError {
            connectionMessage = "The server returned an unreadable dashboard."
        } catch {
            connectionMessage = "Couldn't reach the server. Check the address, network access and certificate."
        }
    }

    func generateInsight() async {
        guard !isGeneratingInsight else { return }
        insight = nil
        insightMessage = nil
        let values = overview?.trend.compactMap(\.steps).filter { $0.isFinite && $0 >= 0 && $0 <= 1_000_000 } ?? []
        guard values.count >= 2, let first = values.first, let last = values.last else {
            insightMessage = "At least two days with step readings are needed."
            return
        }
        #if canImport(FoundationModels)
        if #available(iOS 26.0, *) {
            guard SystemLanguageModel.default.availability == .available else {
                insightMessage = "Apple Intelligence is unavailable. Check device support and Settings."
                return
            }
            isGeneratingInsight = true
            let revision = dataRevision
            defer { isGeneratingInsight = false }
            let direction = first == last ? "the same" : (first < last ? "higher" : "lower")
            let session = LanguageModelSession(instructions: """
                Rewrite the supplied activity observation as one plain sentence. Use only the stated facts.
                Give no advice, goals, diagnosis, predictions, explanations, or medical interpretation.
                """)
            do {
                let response = try await session.respond(
                    to: "There were \(values.count) days with step readings in this view. The last recorded day had \(direction) steps compared with the first recorded day."
                )
                if revision == dataRevision { insight = response.content }
            } catch {
                if revision == dataRevision { insightMessage = "Apple Intelligence couldn't generate a summary." }
            }
            return
        }
        #endif
        insightMessage = "Activity summaries require Apple Intelligence and iOS or iPadOS 26 or later."
    }

    private func clearInsight() {
        dataRevision += 1
        insight = nil
        insightMessage = nil
    }

    private static func overviewURL(from address: String) -> URL? {
        guard var url = URLComponents(string: address.trimmingCharacters(in: .whitespacesAndNewlines)),
              url.scheme?.lowercased() == "https", let host = url.host, !host.isEmpty,
              url.user == nil, url.password == nil, url.query == nil, url.fragment == nil,
              url.path.isEmpty || url.path == "/" else { return nil }
        url.path = "/v1/mobile/overview"
        url.queryItems = [URLQueryItem(name: "timezone", value: TimeZone.current.identifier)]
        return url.url
    }

    private static let demo: HealthOverview = {
        let days = [6_210.0, 7_840, 5_400, 9_100, 7_540, 10_220, 8_450]
        let trend = days.enumerated().map { index, steps in
            HealthDay(
                day: "2025-05-0\(index + 1)", steps: steps,
                sleepHours: [7.4, 8.1, 6.7, 7.9, 8.2, 7.1, 7.8][index],
                activeEnergyKcal: (steps * 0.055).rounded(), basalEnergyKcal: 1_610,
                exerciseMinutes: [31, 42, 20, 50, 35, 61, 42][index],
                distanceKm: (steps * 0.00072 * 10).rounded() / 10
            )
        }
        let date = "2025-05-07T08:00:00Z"
        return HealthOverview(
            schemaVersion: 1, lastUpload: nil, trend: trend,
            latest: [
                "heart_rate": HealthReading(start: date, value: 72, unit: "bpm"),
                "resting_heart_rate": HealthReading(start: date, value: 59, unit: "bpm"),
                "heart_rate_variability": HealthReading(start: date, value: 48, unit: "ms"),
                "vo2_max": HealthReading(start: date, value: 42, unit: "mL/kg/min"),
                "blood_oxygen_saturation": HealthReading(start: date, value: 98, unit: "%"),
                "respiratory_rate": HealthReading(start: date, value: 15, unit: "breaths/min"),
                "apple_stand_hour": HealthReading(start: date, value: 11, unit: "hr")
            ],
            body: HealthBody(weightKg: 72.5, heightM: 1.76, bmi: 23.4),
            workoutCount: 4
        )
    }()
}

private struct SavedConnection: Codable {
    let address: String
    let token: String

    private static let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "PersonalHealth.Backend",
        kSecAttrAccount as String: "Overview"
    ]

    static func load() -> Self? {
        var request = query
        request[kSecReturnData as String] = true
        request[kSecMatchLimit as String] = kSecMatchLimitOne
        var value: CFTypeRef?
        guard SecItemCopyMatching(request as CFDictionary, &value) == errSecSuccess,
              let data = value as? Data else { return nil }
        return try? JSONDecoder().decode(Self.self, from: data)
    }

    func store() -> Bool {
        guard let data = try? JSONEncoder().encode(self) else { return false }
        let attributes: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        ]
        let status = SecItemUpdate(Self.query as CFDictionary, attributes as CFDictionary)
        if status == errSecItemNotFound {
            let item = Self.query.merging(attributes) { _, value in value }
            return SecItemAdd(item as CFDictionary, nil) == errSecSuccess
        }
        return status == errSecSuccess
    }

    static func clear() -> Bool {
        let status = SecItemDelete(query as CFDictionary)
        return status == errSecSuccess || status == errSecItemNotFound
    }
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}
