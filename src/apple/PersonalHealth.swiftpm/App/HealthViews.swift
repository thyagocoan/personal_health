import Charts
import SwiftUI

@MainActor
struct HealthRootView: View {
    @ObservedObject var model: HealthModel
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @State private var selection: HealthSection? = .summary
    @State private var compactColumn: NavigationSplitViewColumn = .detail
    @State private var selectedMetric: HealthMetric?
    @State private var chartMetric: HealthMetric = .steps
    @AppStorage("summary.metrics") private var pinned = "steps,sleep,restingHeartRate,weight,activeEnergy"

    var body: some View {
        NavigationSplitView(preferredCompactColumn: $compactColumn) {
            List(selection: $selection) {
                Section {
                    sidebarLink(.summary)
                }
                Section("Health") {
                    ForEach(HealthSection.categories) { sidebarLink($0) }
                }
                Section {
                    sidebarLink(.connection)
                }
            }
            .listStyle(.sidebar)
            .navigationTitle("Personal Health")
            .navigationSplitViewColumnWidth(min: 215, ideal: 250, max: 300)
        } detail: {
            if selection == .connection {
                connectionPage
                    .navigationTitle("Connection")
                    .navigationBarTitleDisplayMode(.inline)
            } else {
                let section = selection ?? .summary
                dashboard(section)
                    .navigationTitle(section == .summary ? "Personal Health" : section.rawValue)
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar {
                        ToolbarItem(placement: .topBarTrailing) {
                            Button {
                                selection = .connection
                            } label: {
                                Label("Connection", systemImage: "gearshape")
                            }
                        }
                    }
            }
        }
        .tint(.teal)
        .sheet(item: $selectedMetric) { metric in
            metricDetails(metric)
        }
    }

    private func sidebarLink(_ section: HealthSection) -> some View {
        NavigationLink(value: section) {
            Label(section.rawValue, systemImage: section.symbol)
        }
    }

    private func dashboard(_ section: HealthSection) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 24) {
                heading(section)
                if let overview = model.overview {
                    content(section, overview)
                } else if model.isLoading {
                    ProgressView("Connecting to Personal Health")
                } else if section == .clinical {
                    clinical
                } else {
                    ContentUnavailableView {
                        Label("No health data yet", systemImage: "tray")
                    } description: {
                        Text("Connect to your Personal Health server or explore the app with sample data.")
                    } actions: {
                        Button("Connection") { selection = .connection }
                            .buttonStyle(.borderedProminent)
                        Button("Use sample data") { model.showDemo() }
                    }
                }
            }
            .frame(maxWidth: 980, alignment: .leading)
            .padding(20)
            .frame(maxWidth: .infinity)
        }
        .background(Color(uiColor: .systemGroupedBackground))
        .refreshable { await model.refresh() }
    }

    private func heading(_ section: HealthSection) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            if section == .summary {
                Text(section.rawValue)
                    .font(.system(.largeTitle, design: .serif, weight: .semibold))
                    .accessibilityAddTraits(.isHeader)
            }
            if model.isDemo {
                Label("Sample data", systemImage: "eye")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else if let value = model.overview?.lastUpload {
                Label {
                    if let date = parsedInstant(value) {
                        Text("Last import \(date.formatted(date: .abbreviated, time: .shortened))")
                    } else {
                        Text("Last import \(value)")
                    }
                } icon: {
                    Image(systemName: "arrow.down.circle")
                }
                .font(.subheadline)
                .foregroundStyle(.secondary)
            }
            if (!model.isDemo || model.connectionStored), let message = model.connectionMessage {
                Text(message)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder
    private func content(_ section: HealthSection, _ overview: HealthOverview) -> some View {
        switch section {
        case .summary:
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    sectionTitle("Pinned")
                    Spacer()
                    pinMenu
                }
                let metrics = HealthMetric.pinnable.filter { isPinned($0) }
                if metrics.isEmpty {
                    Text("Choose a reading in Edit pins.")
                        .foregroundStyle(.secondary)
                } else {
                    metricGrid(metrics, overview)
                }
            }
            trend(overview, chartMetric, chooseMetric: true)
            sectionTitle("Daily activity and sleep")
            metricGrid([.steps, .exercise, .activeEnergy, .sleep], overview)
            insights
        case .activity:
            trend(overview, .steps)
            sectionTitle("Activity")
            metricGrid([.steps, .exercise, .activeEnergy, .restingEnergy, .distance], overview)
            let layout = dynamicTypeSize.isAccessibilitySize
                ? AnyLayout(VStackLayout(alignment: .leading))
                : AnyLayout(HStackLayout())
            layout {
                Label("Imported workouts", systemImage: "figure.run").font(.headline)
                if !dynamicTypeSize.isAccessibilitySize { Spacer() }
                Text(overview.workoutCount, format: .number).monospacedDigit()
            }
            .padding(18)
            .background(cardBackground)
        case .heart:
            sectionTitle("Latest readings")
            metricGrid([.heartRate, .restingHeartRate, .variability, .cardioFitness, .oxygen, .respiratory], overview)
        case .sleep:
            trend(overview, .sleep)
            sectionTitle("Sleep and related readings")
            metricGrid([.sleep, .temperature, .respiratory, .oxygen], overview)
        case .body:
            sectionTitle("Body measurements")
            metricGrid([.weight, .height, .bmi], overview)
        case .clinical:
            clinical
        case .connection:
            EmptyView()
        }
    }

    private func sectionTitle(_ title: String) -> some View {
        Text(title)
            .font(.title2.weight(.semibold))
            .accessibilityAddTraits(.isHeader)
    }

    private func metricGrid(_ metrics: [HealthMetric], _ overview: HealthOverview) -> some View {
        let columns = dynamicTypeSize.isAccessibilitySize
            ? [GridItem(.flexible())]
            : [GridItem(.adaptive(minimum: 150), spacing: 12)]
        return LazyVGrid(columns: columns, spacing: 12) {
            ForEach(metrics) { metric in
                let reading = metric.reading(in: overview)
                Button {
                    selectedMetric = metric
                } label: {
                    VStack(alignment: .leading, spacing: 10) {
                        Label {
                            Text(metric.title).foregroundStyle(.primary)
                        } icon: {
                            Image(systemName: metric.symbol).foregroundStyle(metric.accent)
                        }
                        .font(.subheadline.weight(.semibold))
                        Text(metric.display(reading.value, unit: reading.unit))
                            .font(.title2.weight(.semibold))
                            .monospacedDigit()
                            .foregroundStyle(.primary)
                        if let date = reading.date {
                            Text(date)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                    .padding(16)
                    .frame(maxWidth: .infinity, minHeight: 112, alignment: .topLeading)
                    .background(cardBackground)
                }
                .buttonStyle(.plain)
                .accessibilityElement(children: .combine)
                .accessibilityHint("Shows reading details")
            }
        }
    }

    private var cardBackground: some View {
        RoundedRectangle(cornerRadius: 19)
            .fill(Color(uiColor: .secondarySystemGroupedBackground))
    }

    private func isPinned(_ metric: HealthMetric) -> Bool {
        pinned.split(separator: ",").contains(Substring(metric.rawValue))
    }

    private var pinMenu: some View {
        Menu {
            ForEach(HealthMetric.pinnable) { metric in
                Button {
                    var values = Set(pinned.split(separator: ",").map(String.init))
                    if values.contains(metric.rawValue) {
                        values.remove(metric.rawValue)
                    } else {
                        values.insert(metric.rawValue)
                    }
                    pinned = values.sorted().joined(separator: ",")
                } label: {
                    Label(
                        isPinned(metric) ? "Unpin \(metric.title)" : "Pin \(metric.title)",
                        systemImage: isPinned(metric) ? "pin.slash" : "pin"
                    )
                }
            }
        } label: {
            Label("Edit pins", systemImage: "pin")
        }
    }

    private func trend(_ overview: HealthOverview, _ metric: HealthMetric, chooseMetric: Bool = false) -> some View {
        let days = overview.trend
        let plotted = days.filter { metric.dailyValue($0) != nil }
        return VStack(alignment: .leading, spacing: 15) {
            sectionTitle("7-day trend")
            if chooseMetric {
                Picker("Trend metric", selection: $chartMetric) {
                    ForEach(HealthMetric.daily) { Text($0.title).tag($0) }
                }
                .pickerStyle(.menu)
            } else {
                Text(metric.title).foregroundStyle(.secondary)
            }
            if plotted.isEmpty {
                Text("No daily totals for this period.").foregroundStyle(.secondary)
            } else {
                Chart(days) { day in
                    if let value = metric.dailyValue(day) {
                        BarMark(x: .value("Day", day.day), y: .value(metric.title, value))
                            .foregroundStyle(metric.accent.gradient)
                            .cornerRadius(4)
                            .accessibilityLabel(Text(formattedDay(day.day)))
                            .accessibilityValue(Text(metric.display(value, unit: metric.unit)))
                    }
                }
                .chartXScale(domain: days.map(\.day))
                .chartXAxis {
                    AxisMarks(values: days.map(\.day)) { value in
                        if let day = value.as(String.self) {
                            AxisValueLabel { Text(String(day.suffix(2))) }
                        }
                    }
                }
                .frame(height: 155)
                .accessibilityLabel(Text("\(metric.title) over the last 7 days"))
                if let first = days.first, let last = days.last {
                    Text("\(formattedDay(first.day)) – \(formattedDay(last.day))")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                if plotted.count < days.count {
                    Text("Gaps are days without a total.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(18)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(cardBackground)
    }

    private func metricDetails(_ metric: HealthMetric) -> some View {
        NavigationStack {
            ScrollView {
                if let overview = model.overview {
                    let reading = metric.reading(in: overview)
                    VStack(alignment: .leading, spacing: 16) {
                        Label(metric.display(reading.value, unit: reading.unit), systemImage: metric.symbol)
                            .font(.largeTitle.weight(.semibold))
                            .foregroundStyle(metric.accent)
                            .accessibilityAddTraits(.isHeader)
                        if let date = reading.date {
                            Text(date).foregroundStyle(.secondary)
                        }
                        if reading.value != nil {
                            Text(model.isDemo ? "Sample data" : metric.source)
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                        }
                        if HealthMetric.daily.contains(metric) {
                            trend(overview, metric)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(20)
                }
            }
            .background(Color(uiColor: .systemGroupedBackground))
            .navigationTitle(metric.title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { selectedMetric = nil }
                }
            }
        }
    }

    private var clinical: some View {
        VStack(alignment: .leading, spacing: 10) {
            Label("Reports and exams", systemImage: "doc.text")
                .font(.title2.weight(.semibold))
            Text("Open Personal Health on your Windows computer to manage lab reports, prescriptions, and upcoming exams.")
                .foregroundStyle(.secondary)
        }
        .padding(18)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(cardBackground)
    }

    private var insights: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("Activity recap", systemImage: "sparkles")
                .font(.title2.weight(.semibold))
                .accessibilityAddTraits(.isHeader)
            Text("Use Apple Intelligence to write a recap of your steps over the past seven days on this device.")
                .font(.subheadline)
                .foregroundStyle(.secondary)
            Button {
                Task { await model.generateInsight() }
            } label: {
                Label("Generate recap", systemImage: "sparkles")
            }
            .buttonStyle(.bordered)
            .disabled(model.isGeneratingInsight)
            if model.isGeneratingInsight {
                ProgressView("Generating recap")
            }
            if let insight = model.insight {
                Text(insight)
            }
            if let message = model.insightMessage {
                Text(message).foregroundStyle(.secondary)
            }
        }
        .padding(18)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(cardBackground)
    }

    private var connectionPage: some View {
        Form {
            Section {
                TextField("https://server:port", text: $model.serverAddress)
                    .keyboardType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .accessibilityLabel("HTTPS server address")
                    .disabled(model.isLoading)
                SecureField("Reader token", text: $model.accessToken)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .disabled(model.isLoading)
                Button {
                    Task { await model.connect() }
                } label: {
                    Label("Connect", systemImage: "wifi")
                }
                .disabled(model.isLoading || model.serverAddress.isEmpty || model.accessToken.isEmpty)
                if model.isLoading {
                    ProgressView("Connecting")
                }
                if let message = model.connectionMessage {
                    Text(message).font(.footnote)
                }
                if !model.isDemo {
                    Button("View summary") { selection = .summary }
                }
            } header: {
                Text("Personal Health server")
            } footer: {
                Text("Enter the HTTPS address of your server. The app saves a working reader token in this device’s Keychain.")
            }
            Section {
                if model.connectionStored {
                    Button("Retry saved connection") { Task { await model.refresh() } }
                        .disabled(model.isLoading)
                    Button("Disconnect", role: .destructive) { model.disconnect() }
                        .disabled(model.isLoading)
                }
                Button("Use sample data") {
                    model.showDemo()
                    selection = .summary
                }
                .disabled(model.isLoading)
            }
        }
    }
}

private enum HealthSection: String, Identifiable {
    case summary = "Summary"
    case activity = "Activity"
    case heart = "Heart & vitals"
    case sleep = "Sleep"
    case body = "Body"
    case clinical = "Clinical"
    case connection = "Connection"

    static let categories: [Self] = [.activity, .heart, .sleep, .body, .clinical]
    var id: Self { self }

    var symbol: String {
        switch self {
        case .summary: "rectangle.grid.2x2"
        case .activity: "figure.walk"
        case .heart: "waveform.path.ecg"
        case .sleep: "moon.stars"
        case .body: "figure.stand"
        case .clinical: "doc.text"
        case .connection: "gearshape"
        }
    }
}

private enum HealthMetric: String, Identifiable {
    case steps, exercise, activeEnergy, restingEnergy, distance, sleep
    case heartRate, restingHeartRate, variability, cardioFitness, oxygen, respiratory, temperature
    case weight, height, bmi

    static let daily: [Self] = [.steps, .exercise, .activeEnergy, .restingEnergy, .distance, .sleep]
    static let pinnable: [Self] = [.steps, .sleep, .restingHeartRate, .weight, .activeEnergy, .exercise, .distance, .oxygen]
    var id: Self { self }

    var labels: (title: String, symbol: String, unit: String) {
        switch self {
        case .steps: ("Steps", "shoeprints.fill", "")
        case .exercise: ("Exercise", "figure.run", "min")
        case .activeEnergy: ("Active energy", "flame", "kcal")
        case .restingEnergy: ("Resting energy", "leaf", "kcal")
        case .distance: ("Walk and run", "map", "km")
        case .sleep: ("Time asleep", "moon.stars", "hr")
        case .heartRate: ("Heart rate", "heart", "bpm")
        case .restingHeartRate: ("Resting heart rate", "heart", "bpm")
        case .variability: ("Heart rate variability", "waveform.path.ecg", "ms")
        case .cardioFitness: ("Cardio fitness", "lungs", "mL/kg/min")
        case .oxygen: ("Blood oxygen", "drop", "%")
        case .respiratory: ("Respiratory rate", "wind", "breaths/min")
        case .temperature: ("Sleeping wrist temperature", "thermometer.medium", "")
        case .weight: ("Weight", "scalemass", "kg")
        case .height: ("Height", "ruler", "cm")
        case .bmi: ("BMI", "figure.stand", "")
        }
    }

    var title: String { labels.title }
    var symbol: String { labels.symbol }
    var unit: String { labels.unit }

    var accent: Color {
        switch self {
        case .heartRate, .restingHeartRate, .variability, .cardioFitness: .pink
        case .sleep, .temperature, .respiratory, .oxygen: .indigo
        case .activeEnergy, .restingEnergy: .orange
        default: .teal
        }
    }

    var source: String {
        switch self {
        case .bmi: "Calculated from weight and height"
        case .height, .weight: "Local health records"
        default: "Apple Health import"
        }
    }

    func dailyValue(_ day: HealthDay) -> Double? {
        switch self {
        case .steps: day.steps
        case .exercise: day.exerciseMinutes
        case .activeEnergy: day.activeEnergyKcal
        case .restingEnergy: day.basalEnergyKcal
        case .distance: day.distanceKm
        case .sleep: day.sleepHours
        default: nil
        }
    }

    func reading(in overview: HealthOverview) -> (value: Double?, unit: String, date: String?) {
        if Self.daily.contains(self) {
            guard let day = overview.trend.last else { return (nil, unit, nil) }
            return (dailyValue(day), unit, formattedDay(day.day))
        }
        switch self {
        case .weight: return (overview.body.weightKg, unit, nil)
        case .height: return (overview.body.heightM.map { $0 * 100 }, unit, nil)
        case .bmi: return (overview.body.bmi, unit, nil)
        default: break
        }

        let key: String
        switch self {
        case .heartRate: key = "heart_rate"
        case .restingHeartRate: key = "resting_heart_rate"
        case .variability: key = "heart_rate_variability"
        case .cardioFitness: key = "vo2_max"
        case .oxygen: key = "blood_oxygen_saturation"
        case .respiratory: key = "respiratory_rate"
        case .temperature: key = "apple_sleeping_wrist_temperature"
        default: return (nil, unit, nil)
        }
        guard let reading = overview.latest[key] else { return (nil, unit, nil) }
        let date = parsedInstant(reading.start)?.formatted(date: .abbreviated, time: .shortened)
        return (reading.value, reading.unit, date)
    }

    func display(_ value: Double?, unit: String) -> String {
        guard let value else { return "Unavailable" }
        let precision = self == .steps ? 0 : 1
        let number = value.formatted(.number.precision(.fractionLength(0...precision)))
        return unit.isEmpty ? number : "\(number) \(unit)"
    }
}

private func parsedInstant(_ text: String) -> Date? {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions.insert(.withFractionalSeconds)
    if let date = formatter.date(from: text) { return date }
    formatter.formatOptions.remove(.withFractionalSeconds)
    return formatter.date(from: text)
}

private func formattedDay(_ text: String) -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.timeZone = TimeZone(secondsFromGMT: 0)
    formatter.dateFormat = "yyyy-MM-dd"
    guard let date = formatter.date(from: text) else { return text }
    formatter.locale = .autoupdatingCurrent
    formatter.setLocalizedDateFormatFromTemplate("MMMd")
    return formatter.string(from: date)
}
