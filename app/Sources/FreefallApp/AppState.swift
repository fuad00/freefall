import AppKit
import AVFoundation
import Combine
import FreefallClient
import FreefallCore
import Security

/// One executed line and its six clocks (ms), for the popover and History.
struct Step: Identifiable, Codable, Equatable {
    enum Status: String, Codable { case done, active, waiting, todo, failed }
    var id: String  // cmd_id
    var line: String
    var text: String  // plain words: "Typed \"Jev\""
    var status: Status
    var ok = true
    var via = ""
    var see: Double?, send: Double?, think: Double?, act: Double?, app: Double?, check: Double?
    var waitedMs: Double?  // confirmation wait inside Act
    var confidence: Double?  // confidence of the resolved target, 0..1 when reported
    var confidenceLabel: String? {
        confidence.map { "\(Int(($0 * 100).rounded()))% confidence" }
    }
    var totalMs: Double { [see, send, think, act, app, check].compactMap { $0 }.reduce(0, +) }
}

struct TaskRecord: Identifiable, Codable, Equatable {
    /// A UUID the app assigns when it first sees the task. Older history.json
    /// records kept the brain's task id here; they still load.
    var id: String
    /// "<brain session>/<task id>": the brain numbers tasks from 1 in every
    /// session, so the raw task id is not unique. Nil in older records.
    var run: String?
    var title: String
    var state: String  // active | queued | done | stopped
    var started: Date
    var ended: Date?
    var mode: String
    var notes: [String] = []
    var steps: [Step] = []
    var duration: Double { (ended ?? Date()).timeIntervalSince(started) }
    var landed: Bool { state == "done" }
}

/// History bookkeeping: brain events land on the record of their own run.
enum TaskBook {
    static func run(session: String?, task: String) -> String { "\(session ?? "")/\(task)" }

    /// Applies a task update; a task first seen gets a new record (fresh
    /// UUID, start time and mode) even when an older run had the same task id.
    static func update(_ t: TaskUpdated, session: String?, mode: String, in tasks: inout [TaskRecord], now: Date = Date()) {
        let key = run(session: session, task: t.task_id)
        if let i = tasks.firstIndex(where: { $0.run == key }) {
            tasks[i].state = t.state
            tasks[i].title = t.title
            if let n = t.notes { tasks[i].notes = n }
            if t.state == "done" || t.state == "stopped" { tasks[i].ended = tasks[i].ended ?? now }
        } else {
            let ended: Date? = t.state == "done" || t.state == "stopped" ? now : nil
            tasks.insert(TaskRecord(id: UUID().uuidString, run: key, title: t.title, state: t.state, started: now, ended: ended,
                                    mode: mode, notes: t.notes ?? []), at: 0)
        }
    }

    /// The active task of this session (never a stale record from history).
    static func activeIndex(session: String?, in tasks: [TaskRecord]) -> Int? {
        let prefix = run(session: session, task: "")
        return tasks.firstIndex { $0.state == "active" && ($0.run?.hasPrefix(prefix) ?? false) }
    }

    /// Records a finished command as a step of the active task, matching
    /// command ids within that record only.
    static func record(_ step: Step, session: String?, in tasks: inout [TaskRecord]) {
        guard let i = activeIndex(session: session, in: tasks) else { return }
        if let j = tasks[i].steps.firstIndex(where: { $0.id == step.id }) { tasks[i].steps[j] = step } else { tasks[i].steps.append(step) }
    }

    /// The step a clock report belongs to: command ids restart with each
    /// brain session, so only this session's records are searched.
    static func stepIndex(cmd: String, session: String?, in tasks: [TaskRecord]) -> (Int, Int)? {
        let prefix = run(session: session, task: "")
        for i in tasks.indices where tasks[i].run?.hasPrefix(prefix) ?? false {
            if let j = tasks[i].steps.firstIndex(where: { $0.id == cmd }) { return (i, j) }
        }
        return nil
    }
}

enum ConnectionStatus: Equatable { case off, connecting, connected, unreachable(String) }

/// The brain uses Listening between tasks even when the client microphone is closed.
struct MenuBarActivity {
    let label: BuddyState
    let microphoneOpen: Bool

    var displayLabel: BuddyState {
        guard label == .idle || label == .listening else { return label }
        return microphoneOpen ? .listening : .idle
    }

    var isActive: Bool {
        microphoneOpen || label == .thinking || label == .working || label == .waiting
    }
}

/// App-wide state. Settings persist in UserDefaults, history in Application
/// Support, API keys in the Keychain (never in files).
final class AppState: ObservableObject {
    static let shared = AppState()

    static let driveProviders = BrainLaunch.providers.filter { !$0.scripted }

    static func driveAllowed(provider: String, consent: Bool) -> Bool {
        consent && driveProviders.contains { $0.name == provider }
    }

    static func driveConfiguration(provider: String, consent: Bool) -> SessionConfig? {
        guard driveAllowed(provider: provider, consent: consent) else { return nil }
        var config = SessionConfig()
        config.mode = .drive
        config.driveConsent = consent
        return config
    }

    var canDrive: Bool { Self.driveAllowed(provider: provider, consent: driveConsent) }
    @Published var brainURL: String { didSet { defaults.set(brainURL, forKey: "brainURL") } }
    @Published var catalogRevision = UUID()
    @Published var compatibleURL: String {
        didSet {
            if let url = BrainLaunch.compatibleURL(compatibleURL) { defaults.set(url, forKey: "compatibleURL") }
        }
    }
    @Published var provider: String { didSet { defaults.set(provider, forKey: "provider") } }
    @Published var model: String {
        didSet {
            defaults.set(model, forKey: "model")
            if provider == "Custom" { defaults.set(model, forKey: "customModel") }
            if provider == "Local" { defaults.set(model, forKey: "ollamaModel") }
        }
    }

    var usesLocalVoice: Bool { provider == "Local" || provider == "Custom" }

    func selectProvider(_ name: String) {
        if provider == "Local" { defaults.set(model, forKey: "ollamaModel") }
        if provider == "Custom" { defaults.set(model, forKey: "customModel") }
        provider = name
        let fallback = BrainLaunch.provider(named: name).defaultModel
        switch name {
        case "Local": model = defaults.string(forKey: "ollamaModel") ?? fallback
        case "Custom": model = defaults.string(forKey: "customModel") ?? fallback
        default: model = fallback
        }
    }
    @Published var driveConsent: Bool {
        didSet {
            defaults.set(driveConsent, forKey: "driveConsent")
            guard oldValue != driveConsent else { return }
            if !driveConsent { disableDrive() }
            else if onboarded { connect() }
        }
    }
    /// Master confirmation preference, including target and destination questions.
    @Published var confirmRisky: Bool { didSet { defaults.set(confirmRisky, forKey: "confirmRisky"); captureChanged(oldValue != confirmRisky) } }
    /// Point and ask instead of acting when a resolved target's confidence is
    /// below this (default 0.6; 0 turns it off). Sent in session.create.
    @Published var actMinConfidence: Double {
        didSet {
            let clamped = min(max(actMinConfidence, 0), 1)
            if clamped != actMinConfidence {
                actMinConfidence = clamped
                return
            }
            defaults.set(actMinConfidence, forKey: "actMinConfidence")
        }
    }
    @Published var countdown: Int { didSet { defaults.set(countdown, forKey: "countdown") } }
    @Published var showBuddy: Bool { didSet { defaults.set(showBuddy, forKey: "showBuddy"); overlay.model.visible = showBuddy } }
    @Published var followCursor: Bool { didSet { defaults.set(followCursor, forKey: "followCursor"); overlay.model.followPointer = followCursor } }
    @Published var speed: Double { didSet { defaults.set(speed, forKey: "speed") } }
    @Published var letModelSeeFreefall: Bool { didSet { defaults.set(letModelSeeFreefall, forKey: "seeFreefall") } }
    /// On-device text recognition adds visible labels when an app exposes few
    /// accessibility controls. Off: only the Accessibility tree is listed.
    @Published var textRecognitionEnabled: Bool {
        didSet {
            defaults.set(textRecognitionEnabled, forKey: "textRecognition")
            captureChanged(oldValue != textRecognitionEnabled)
        }
    }
    @Published var onboarded: Bool { didSet { defaults.set(onboarded, forKey: "onboarded") } }
    /// `screen` (default): the whole display goes to the model. `app`: Private
    /// mode, only `privateApp`'s windows.
    @Published var captureMode: CaptureMode { didSet { defaults.set(captureMode.rawValue, forKey: "captureMode"); captureChanged(oldValue != captureMode) } }
    @Published var privateApp: String { didSet { defaults.set(privateApp, forKey: "privateApp"); captureChanged(oldValue != privateApp && captureMode == .app) } }
    /// The companies the user accepted in the disclosure (what Freefall
    /// sends, and to whom). Stored as a set, so turning Live on or switching
    /// the model to a company not in it asks again before any frame or audio
    /// goes there.
    @Published var consent: Disclosure.Consent {
        didSet { defaults.set(consent.stored, forKey: "disclosureRecipients") }
    }
    /// Live was asked for, but its company is not accepted yet: the
    /// disclosure names it, and accepting turns Live on.
    @Published var wantsLive = false
    /// Who receives data right now (with the Live model while Live is on or asked for).
    var shownRecipients: [String] { recipients(includeLive: live || wantsLive) }
    /// Accepted, and the acceptance covers everyone who would receive data now.
    /// No frame is sent before this (connect() waits for it).
    var disclosureAccepted: Bool { consent.covers(shownRecipients) }
    /// Set when something wanted to connect before the disclosure was accepted.
    @Published var needsDisclosure = false
    /// Shows the disclosure window (set by the app delegate).
    var showDisclosure: () -> Void = {}

    @Published var autoStartBrain: Bool { didSet { defaults.set(autoStartBrain, forKey: "autoStartBrain") } }
    /// How much pointer motion counts as "you took control" in Drive.
    @Published var pointerTolerance: PointerTolerance {
        didSet {
            defaults.set(pointerTolerance.rawValue, forKey: "pointerTolerance")
            if pointerTolerance != oldValue, session != nil { connect() }  // the input tap reads it at session start
        }
    }

    // Spoken replies (Settings > Voice). Applied to the next session.
    @Published var voiceOn: Bool { didSet { defaults.set(voiceOn, forKey: "voiceOn"); speechChanged() } }
    @Published var voiceEngine: SpeechSettings.Engine { didSet { defaults.set(voiceEngine.rawValue, forKey: "voiceEngine"); speechChanged() } }
    @Published var voiceName: String { didSet { defaults.set(voiceName, forKey: "voiceName"); speechChanged() } }
    @Published var voiceRate: Double { didSet { defaults.set(voiceRate, forKey: "voiceRate"); speechChanged() } }

    var speechSettings: SpeechSettings {
        SpeechSettings(enabled: voiceOn, engine: usesLocalVoice ? .system : voiceEngine, voice: voiceName.isEmpty ? nil : voiceName, rate: voiceRate)
    }

    /// The running session keeps its engine; swap it for the new settings.
    func speechChanged() {
        session?.setSpeech(speechSettings, key: { KeychainStore.read(account: "OPENAI_API_KEY") })
    }

    @Published var status: ConnectionStatus = .off {
        didSet {
            if status != .connected && handsFree { pauseForReconnect() }
            if handsFreeState.awaitingConnection, case .unreachable(let why) = status {
                handsFreeState = handsFreeState.afterFailure
                handsFreeNote = why
            }
        }
    }
    @Published var handsFreeState = HandsFreeState.off
    var handsFreePending: Bool { handsFreeState.pending }
    var handsFree: Bool { handsFreeState == .active }
    @Published var handsFreeNote: String?
    var detector = PhraseDetector()
    var localVoiceSession = false
    var micGeneration = UUID()
    var echoFrames = 0
    @Published var label: BuddyState = .idle
    @Published var tasks: [TaskRecord] = []
    @Published var draft = ""
    @Published var listening = false
    @Published var live = false
    @Published var liveDetail: String?
    @Published var liveProvider: String { didSet { defaults.set(liveProvider, forKey: "liveProvider") } }
    /// One line about the brain: who runs it, or what went wrong, in plain words.
    @Published var brainNote: String?
    /// "Use my ChatGPT plan": is the user's Codex CLI there and signed in (category only).
    @Published var chatgptSignIn: ChatGPTPlan.SignIn = .unchecked
    let defaults: UserDefaults
    let overlay = OverlayController()
    let brain = BrainProcess()
    var pendingText: [String] = []
    var session: ClientSession?
    let mic = MicStreamer()
    var audioSeq: UInt32 = 0
    var confirmStarted: [String: Date] = [:]
    /// The brain session task and command ids belong to (set on connect).
    var brainSession: String?

    init(store: UserDefaults = .standard) {
        defaults = store
        let d = store
        brainURL = d.string(forKey: "brainURL") ?? Freefall.defaultBrainURL
        compatibleURL = d.string(forKey: "compatibleURL") ?? ""
        if d.string(forKey: "provider") == "LiteLLM" {
            d.set("Custom", forKey: "provider")
            if let names = d.stringArray(forKey: "disclosureRecipients"),
               let host = URL(string: d.string(forKey: "compatibleURL") ?? "")?.host {
                d.set(names.map { $0 == "LiteLLM" ? host : $0 }, forKey: "disclosureRecipients")
            }
        }
        let saved = d.string(forKey: "provider") ?? "OpenAI"
        if Self.driveProviders.contains(where: { $0.name == saved }) {
            provider = saved
            model = d.string(forKey: "model") ?? BrainLaunch.provider(named: saved).defaultModel
        } else {
            // A scripted demo must never become a real task after upgrading.
            provider = "Custom"
            model = d.string(forKey: "customModel") ?? ""
            d.set(false, forKey: "driveConsent")
            d.set("Custom", forKey: "provider")
            d.set(d.string(forKey: "customModel") ?? "", forKey: "model")
        }
        driveConsent = d.bool(forKey: "driveConsent")
        confirmRisky = d.object(forKey: "confirmRisky") as? Bool ?? true
        actMinConfidence = min(max(d.object(forKey: "actMinConfidence") as? Double ?? 0.6, 0), 1)
        countdown = d.object(forKey: "countdown") as? Int ?? 3
        showBuddy = d.object(forKey: "showBuddy") as? Bool ?? true
        followCursor = d.object(forKey: "followCursor") as? Bool ?? true
        speed = d.object(forKey: "speed") as? Double ?? 0.5
        letModelSeeFreefall = d.bool(forKey: "seeFreefall")
        textRecognitionEnabled = d.object(forKey: "textRecognition") as? Bool ?? true
        onboarded = d.bool(forKey: "onboarded")
        captureMode = CaptureMode(rawValue: d.string(forKey: "captureMode") ?? "") ?? .defaultMode
        privateApp = d.string(forKey: "privateApp") ?? ""
        consent = Disclosure.Consent()
        liveProvider = LiveProviders.forApp(d.string(forKey: "liveProvider"))
        autoStartBrain = d.object(forKey: "autoStartBrain") as? Bool ?? true
        voiceOn = d.object(forKey: "voiceOn") as? Bool ?? true
        voiceEngine = SpeechSettings.Engine(rawValue: d.string(forKey: "voiceEngine") ?? "") ?? .system  // cloud is opt-in
        voiceName = d.string(forKey: "voiceName") ?? ""
        voiceRate = d.object(forKey: "voiceRate") as? Double ?? 0.5
        pointerTolerance = PointerTolerance(rawValue: d.string(forKey: "pointerTolerance") ?? "") ?? .standard
        tasks = HistoryStore.load()
        // Before the set existed a plain flag was stored. An old `true`
        // counts as accepted for the current recipients (Live off): turning
        // Live on, or a new company, asks again.
        consent = Disclosure.Consent.load(stored: d.stringArray(forKey: "disclosureRecipients"),
                                          legacyAccepted: d.bool(forKey: "disclosureAccepted"),
                                          legacyRecipients: { self.recipients(includeLive: false) })
        if d.object(forKey: "disclosureAccepted") != nil {
            d.set(consent.stored, forKey: "disclosureRecipients")
            d.removeObject(forKey: "disclosureAccepted")
        }
    }

    var providerSpec: String { BrainLaunch.spec(provider: provider, model: model) }

    // MARK: - What leaves the Mac

    /// Who receives data: the model's company, the Live model's (only while
    /// Live is on), and OpenAI when its key is saved (speech-to-text and the
    /// safety check).
    func recipients(includeLive: Bool) -> [String] {
        if provider == "Custom" { return [URL(string: compatibleURL)?.host ?? "Custom"] }
        return Disclosure.recipients(provider: provider, model: model, liveProvider: includeLive && !usesLocalVoice ? LiveProviders.forApp(liveProvider) : nil,
                              openAIKey: !usesLocalVoice && KeychainStore.has(account: "OPENAI_API_KEY"), localBaseURL: localBaseURL)
    }

    /// Where the Local (Ollama) model runs, as the brain will read it.
    var localBaseURL: String? {
        let config = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/freefall/config.toml")
        return Disclosure.ollamaBaseURL(env: ProcessInfo.processInfo.environment,
                                        configText: try? String(contentsOf: config, encoding: .utf8))
    }

    var disclosureText: String { Disclosure.firstRun(recipients: shownRecipients) }

    /// The app Private mode shares, nil when none is picked.
    var sharedApp: String? { privateApp.isEmpty ? nil : privateApp }

    var menuBarActivity: MenuBarActivity {
        MenuBarActivity(label: status == .connected ? label : .idle, microphoneOpen: listening || live || handsFree)
    }

    /// The streaming indicator line, while connected.
    var sendingText: String {
        Disclosure.indicator(capture: captureMode, targetApp: sharedApp, recipients: recipients(includeLive: live),
                             active: menuBarActivity.isActive)
    }

    /// Apps Private mode can share: running apps with a Dock icon, not Freefall.
    static func shareableApps() -> [String] {
        let own = ProcessInfo.processInfo.processIdentifier
        let names = NSWorkspace.shared.runningApplications
            .filter { $0.activationPolicy == .regular && $0.processIdentifier != own }
            .compactMap(\.localizedName)
        return Array(Set(names)).sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }
    }

    /// A capture change takes effect on a fresh session.
    func captureChanged(_ changed: Bool) {
        guard changed, session != nil else { return }
        connect()
    }

    func acceptDisclosure() {
        let wanted = needsDisclosure  // something tried to connect before
        let liveWanted = wantsLive
        consent.accept(shownRecipients)
        needsDisclosure = false
        wantsLive = false
        if liveWanted {
            setLive(true)  // connects too when needed
        } else if wanted || !pendingText.isEmpty {
            connect()
        }
    }

    /// Shown under the disclosure when it comes back: the companies added
    /// since the user last agreed (nil on the first run).
    var disclosureNewLine: String? {
        consent.accepted == nil ? nil : Disclosure.newRecipientsLine(consent.unaccepted(shownRecipients))
    }

    var menuBarTitle: String {
        Disclosure.menuBarTitle(capture: captureMode, targetApp: sharedApp, recipients: recipients(includeLive: live),
                                active: menuBarActivity.isActive)
    }

    /// Keychain accounts handed to the brain we start, as environment variables
    /// of that process only: the selected provider's, the Live model's, and
    /// OpenAI's (speech-to-text, safety checker). Read only for our own brain.
    var keyAccountsForBrain: [String] {
        BrainLaunch.brainKeyAccounts(provider: provider, liveProvider: LiveProviders.forApp(liveProvider))
    }

    /// What to say when the app uses a brain it did not start.
    var externalBrainNote: String {
        let account = BrainLaunch.provider(named: provider).keyAccount
        return BrainLaunch.externalBrainNote(brainURL: brainURL, provider: provider,
                                             keySaved: account.map { KeychainStore.has(account: $0) } ?? false)
    }

    var current: TaskRecord? { tasks.first { $0.state == "active" } }
    var recent: [TaskRecord] { Array(tasks.filter { $0.state != "active" }.prefix(3)) }

    // MARK: - Session

    private var connectionAttempt = UUID()

    private func disableDrive() {
        connectionAttempt = UUID()
        setHandsFree(false)
        if live { endLive(notify: true) }
        session?.close()
        session = nil
        if listening {
            listening = false
            mic.stop()
            overlay.model.set(state: .idle)
        }
        pendingText.removeAll()
        localVoiceSession = false
        status = .off
        brainNote = driveConsent ? "Choose a model provider in Settings > Models." : "Enable Drive in Settings > Safety."
    }

    func connect(forHandsFree: Bool = false) {
        guard canDrive else { disableDrive(); return }
        if forHandsFree && handsFreeState == .off { handsFreeState = .requested }
        pauseForReconnect()
        let attempt = UUID()
        connectionAttempt = attempt
        session?.close()
        session = nil
        // Nothing is captured or sent before the user accepted the disclosure.
        guard disclosureAccepted else {
            setHandsFree(false)
            status = .off
            needsDisclosure = true
            showDisclosure()
            return
        }
        guard let url = BrainLaunch.sessionURL(brainURL) else {
            let why = "Enter a valid ws:// or wss:// address in Settings > Brain."
            status = .unreachable(why)
            brainNote = why
            pendingText.removeAll()
            return
        }
        status = .connecting
        guard autoStartBrain, BrainLaunch.localEndpoint(url.absoluteString) != nil else {
            brainNote = brain.running ? nil : externalBrainNote  // keys are never pushed to a brain we did not start
            openSession(at: url)
            return
        }
        var endpoint: String?
        if provider == "Custom" {
            guard let valid = BrainLaunch.compatibleURL(compatibleURL),
                  !model.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                let why = "Enter a custom model and HTTPS base URL in Settings > Models."
                status = .unreachable(why)
                brainNote = why
                pendingText.removeAll()
                return
            }
            endpoint = valid
        }
        brainNote = brain.running ? nil : "Starting the brain"
        let accounts = keyAccountsForBrain
        brain.ensure(brainURL: url.absoluteString, providerSpec: providerSpec, endpoint: endpoint, keys: { KeychainStore.keys(for: accounts) }) { [weak self] outcome in
            // A newer connect() owns the session now; this completion is stale.
            guard let self, self.connectionAttempt == attempt else { return }
            switch outcome {
            case .started:
                self.brainNote = nil
                self.openSession(at: url, owned: true)
            case .alreadyRunning:
                self.brainNote = self.brain.running ? nil : self.externalBrainNote
                self.openSession(at: url)
            case .failed(let why):
                self.brainNote = why
                self.status = .unreachable(why)
                self.pendingText.removeAll()
            }
        }
    }

    /// A key or the model changed: restart the brain we started so it picks them up.
    func brainSettingsChanged() {
        guard canDrive else { disableDrive(); return }
        pauseForReconnect()
        if usesLocalVoice { setLive(false) }
        if provider == "Custom" {
            if model.isEmpty || BrainLaunch.compatibleURL(compatibleURL) == nil {
                connectionAttempt = UUID()
                session?.close()
                session = nil
                status = .unreachable("Choose a model and base URL.")
                brainNote = nil
                return
            }
        }
        guard brain.running else {
            if session != nil { connect() }
            else if case .unreachable = status, onboarded { connect() }
            return
        }
        DispatchQueue.global().async { [self] in
            brain.stop()
            DispatchQueue.main.async { self.connect() }
        }
    }

    func openSession(at url: URL, owned: Bool = false) {
        guard var cfg = Self.driveConfiguration(provider: provider, consent: driveConsent) else {
            disableDrive()
            return
        }
        localVoiceSession = owned
        session?.close()
        cfg.brainURL = url
        cfg.captureMode = captureMode
        cfg.targetApp = captureMode == .app ? sharedApp : nil  // Private mode: input and capture stay in that app
        cfg.confirmations = confirmRisky
        cfg.actMinConfidence = actMinConfidence
        cfg.captureEnabled = disclosureAccepted
        cfg.pointerTolerance = pointerTolerance
        cfg.capture.includeOwnWindows = letModelSeeFreefall
        cfg.textRecognitionEnabled = textRecognitionEnabled
        overlay.setVisibleToCapture(letModelSeeFreefall)
        cfg.speakLive = true
        cfg.speech = speechSettings
        // Read only when the cloud voice is picked; it stays in this process.
        cfg.speechKey = { KeychainStore.read(account: "OPENAI_API_KEY") }
        let s = ClientSession(config: cfg, overlay: overlay)
        s.events.onStop = { [weak self, weak s] in
            guard let self, let s, self.session === s else { return }
            self.setHandsFree(false)
        }
        s.events.connected = { [weak self, weak s] c in
            guard let self, let s, self.session === s else { return }
            self.status = .connected
            // A previous session's Paused/Working label would discard every new mic frame.
            self.label = .idle
            self.brainSession = c.session
            if self.handsFreeState.awaitingConnection {
                self.handsFreeState = .off
                self.beginHandsFree()
            }
            let queued = self.pendingText
            self.pendingText.removeAll()
            queued.forEach { self.session?.sendText($0) }
            if self.live { s.startLive(provider: LiveProviders.forApp(self.liveProvider)) }  // a reconnect keeps Live on
        }
        s.events.disconnected = { [weak self, weak s] why in
            // A session we closed on purpose (reconnect) reports late; ignore it.
            guard let self, let s, self.session === s else { return }
            let retry = self.status == .connected && self.handsFreeState != .off
            self.status = .unreachable(why)
            self.pendingText.removeAll()
            if retry {
                DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [weak self, weak s] in
                    guard let self, let s, self.session === s, self.handsFreeState.awaitingConnection,
                          case .unreachable = self.status else { return }
                    self.connect()
                }
            }
            if self.live { self.endLive(notify: false) }
        }
        s.events.liveState = { [weak self, weak s] l in
            guard let self, let s, self.session === s else { return }
            self.liveDetail = l.error ?? l.provider.map { "\($0.split(separator: ":").last ?? "") · \(Int((l.fps ?? 1).rounded())) fps" }
            if !l.on && self.live {
                self.endLive(notify: false)
                if let error = l.error { self.overlay.model.showError(error) }
            }
        }
        s.events.label = { [weak self, weak s] l in
            guard let self, let s, self.session === s else { return }
            self.label = BuddyState(label: l.label)
        }
        s.events.task = { [weak self] t in self?.taskUpdated(t) }
        s.events.commandDone = { [weak self] c, out in self?.commandDone(c, out) }
        s.events.clock = { [weak self] c in self?.clock(c) }
        s.events.log = { NSLog("Freefall: %@", $0) }
        status = .connecting
        session = s
        s.start()
    }

    func ask(_ text: String) {
        guard canDrive else { disableDrive(); return }
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        if let session, status == .connected, disclosureAccepted {
            session.sendText(t)  // also resumes input after a stop
        } else {
            // Sent once the session is up (the brain may take a few seconds to start).
            pendingText.append(t)
            if status != .connecting { connect() }
        }
        draft = ""
    }

    func stop() {
        if handsFree || handsFreePending { setHandsFree(false) }
        pendingText.removeAll()  // a request still waiting for the brain is dropped too
        session?.userStop()
    }

    // MARK: - Live

    /// Live on: the mic streams continuously to the live model, which watches
    /// the screen and acts through the same safety gate and modes.
    func setLive(_ on: Bool) {
        if on && (!canDrive || usesLocalVoice) { return }
        if on == live { return }
        if !on { wantsLive = false; endLive(notify: true); return }
        // The Live model's company must be in what the user accepted; if it
        // is new, ask first (accepting turns Live on). No audio or frame before.
        guard consent.covers(recipients(includeLive: true)) else {
            wantsLive = true
            needsDisclosure = true
            showDisclosure()
            return
        }
        if listening { stopListening() }
        mic.onLevel = { [weak self] lv in DispatchQueue.main.async { self?.overlay.model.setMicLevel(lv) } }
        mic.onChunk = { [weak self] c in
            guard let self, self.live else { return }
            self.audioSeq &+= 1
            self.session?.sendAudio(c, seq: self.audioSeq)
        }
        do { try mic.start() } catch {
            overlay.model.showError("Microphone unavailable")
            return
        }
        live = true
        liveDetail = "Starting"
        if let session, status == .connected { session.startLive(provider: LiveProviders.forApp(liveProvider)) } else if status != .connecting { connect() }
        overlay.model.set(state: .listening)
    }

    func endLive(notify: Bool) {
        guard live else { return }
        live = false
        liveDetail = nil
        mic.stop()
        if notify { session?.stopLive() }
        overlay.model.setMicLevel(0)
        overlay.model.set(state: .idle)
    }

    /// Push to talk: hold ⌃Space. In Live mode the mic is already open.
    func startListening() {
        guard canDrive else { disableDrive(); return }
        if handsFree || handsFreePending { setHandsFree(false) }
        session?.stopSpeaking()  // the talk shortcut silences Freefall at once
        guard !listening, !live else { return }
        guard disclosureAccepted else { needsDisclosure = true; showDisclosure(); return }
        if session == nil || status != .connected { connect() }
        session?.resumeInput()
        mic.onLevel = { [weak self] lv in DispatchQueue.main.async { self?.overlay.model.setMicLevel(lv) } }
        mic.onChunk = { [weak self] c in
            guard let self else { return }
            self.audioSeq &+= 1
            self.session?.sendAudio(c, seq: self.audioSeq)
        }
        do {
            try mic.start()
            listening = true
            overlay.model.set(state: .listening)
        } catch {
            overlay.model.showError("Microphone unavailable")
        }
    }

    func stopListening() {
        guard listening, !live else { return }
        mic.stop()
        listening = false
        session?.endAudio()
        overlay.model.set(state: .thinking)
    }

    // MARK: - Task bookkeeping

    func taskUpdated(_ t: TaskUpdated) {
        TaskBook.update(t, session: brainSession, mode: InputMode.drive.rawValue, in: &tasks)
        HistoryStore.save(tasks)
    }

    func commandDone(_ c: WireCommand, _ out: ExecOutcome) {
        var s = Step(id: c.cmd_id, line: c.line, text: Step.words(for: c.line), status: out.ok ? .done : .failed, ok: out.ok, via: out.via)
        if let w = confirmStarted.removeValue(forKey: c.cmd_id) { s.waitedMs = Date().timeIntervalSince(w) * 1000 }
        TaskBook.record(s, session: brainSession, in: &tasks)
    }

    func clock(_ c: ClockReport) {
        guard let (i, j) = TaskBook.stepIndex(cmd: c.cmd_id, session: brainSession, in: tasks) else { return }
        tasks[i].steps[j].see = c.obs
        tasks[i].steps[j].send = c.net
        tasks[i].steps[j].think = c.inf
        tasks[i].steps[j].act = c.disp
        tasks[i].steps[j].app = c.app
        tasks[i].steps[j].check = c.fb
        if let confidence = c.confidence { tasks[i].steps[j].confidence = confidence }
        HistoryStore.save(tasks)
    }
}

extension Step {
    /// Plain words for a command line ("click 712 116" -> "Clicked").
    static func words(for line: String) -> String {
        guard let c = CommandParser.parse(line)?.command else { return line }
        switch c {
        case .type(let t): return "Typed \"\(t)\""
        case .click: return "Clicked"
        case .double: return "Double-clicked"
        case .press(let k): return "Pressed \(k.joined(separator: "+"))"
        case .scroll: return "Scrolled"
        case .drag: return "Dragged"
        case .move: return "Moved"
        case .wait(let ms): return "Waited \(ms) ms"
        case .say(let t): return "Said \"\(t)\""
        case .done(let t): return t.isEmpty ? "Done" : t
        case .inspect: return "Looked closer"
        case .pressElement: return "Pressed"
        case .typeElement(_, let t): return "Typed \"\(t)\""
        case .focusElement: return "Focused"
        case .open(let name): return "Opened \(name)"
        case .pointAt(_, _, let l), .pointElement(_, let l): return l.isEmpty ? "Pointed" : "Pointed at \"\(l)\""
        case .draw(let d): return DrawWords.done(d)
        case .clearInk: return "Cleared the drawings"
        default: return line
        }
    }
}

enum HistoryStore {
    static var url: URL {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("Freefall")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("history.json")
    }
    static func load() -> [TaskRecord] {
        guard let d = try? Data(contentsOf: url) else { return [] }
        return (try? JSONDecoder().decode([TaskRecord].self, from: d)) ?? []
    }
    static func save(_ t: [TaskRecord]) {
        if let d = try? JSONEncoder().encode(Array(t.prefix(200))) { try? d.write(to: url, options: .atomic) }
    }
}

/// Permission checks; none of these prompt.
final class PermissionsModel: ObservableObject {
    @Published var screen = CGPreflightScreenCaptureAccess()
    @Published var accessibility = AXIsProcessTrusted()
    // Microphone state lives in MicrophonePermission (FreefallClient/Audio.swift).
    private var timer: Timer?

    func poll() {
        stopPolling()
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.refresh() }
    }
    func stopPolling() {
        timer?.invalidate()
        timer = nil
    }
    func refresh() {
        screen = CGPreflightScreenCaptureAccess()
        accessibility = AXIsProcessTrusted()
    }
    static func open(_ pane: String) {
        // macOS lists an app under a privacy setting only after the app has asked for it.
        switch pane {
        case "Privacy_Microphone":
            if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
                AVCaptureDevice.requestAccess(for: .audio) { _ in }
                return
            }
        case "Privacy_ScreenCapture":
            if !CGPreflightScreenCaptureAccess() { _ = CGRequestScreenCaptureAccess() }
        case "Privacy_Accessibility":
            if !AXIsProcessTrusted() {
                _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
            }
        default: break
        }
        if let u = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(pane)") { NSWorkspace.shared.open(u) }
    }
}
