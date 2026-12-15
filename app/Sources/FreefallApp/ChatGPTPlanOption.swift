import Foundation
import FreefallClient
import FreefallCore
import SwiftUI

/// "Use my ChatGPT plan" for Settings and onboarding. Off by default: it is
/// on only while the provider is ChatGPT plan, which the user picks.
extension AppState {
    var useChatGPTPlan: Bool { provider == ChatGPTPlan.providerName }

    func setUseChatGPTPlan(_ on: Bool) {
        guard on != useChatGPTPlan else { return }
        if on {
            defaults.set(provider, forKey: "providerBeforeChatGPT")
            defaults.set(model, forKey: "modelBeforeChatGPT")
            provider = ChatGPTPlan.providerName
            model = BrainLaunch.provider(named: provider).defaultModel
        } else {
            let previous = defaults.string(forKey: "providerBeforeChatGPT") ?? "OpenAI"
            if Self.driveProviders.contains(where: { $0.name == previous }) {
                provider = previous
                model = defaults.string(forKey: "modelBeforeChatGPT") ?? BrainLaunch.provider(named: previous).defaultModel
            } else {
                selectProvider("Custom")
            }
        }
        brainSettingsChanged()
    }

    /// Look for the Codex CLI and ask it whether it is signed in. Runs only
    /// `codex login status`; its output becomes a category and is dropped.
    /// Codex's own credential files are never opened.
    func checkChatGPTPlan() {
        let env = ProcessInfo.processInfo.environment
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let nvm = (try? FileManager.default.contentsOfDirectory(atPath: home + "/.nvm/versions/node"))?
                .map { "\(home)/.nvm/versions/node/\($0)/bin" } ?? []
            let result: ChatGPTPlan.SignIn
            if let codex = ChatGPTPlan.find(path: env["PATH"], home: home, explicit: env["FREEFALL_CODEX_BIN"],
                                            nvmBins: nvm, isTrusted: { ChatGPTPlan.trustedExecutable($0) }) {
                result = Self.loginStatus(codex, env: ChatGPTPlan.childEnvironment(env, codex: codex, home: home,
                                                                                   nvmBins: nvm), home: home)
            } else {
                result = .missing
            }
            DispatchQueue.main.async { self?.chatgptSignIn = result }
        }
    }

    private static func loginStatus(_ codex: String, env: [String: String], home: String) -> ChatGPTPlan.SignIn {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: codex)
        p.arguments = ["login", "status"]
        p.environment = env  // trimmed: no keys, trusted PATH folders only
        p.currentDirectoryURL = URL(fileURLWithPath: home)
        let out = Pipe()
        p.standardOutput = out
        p.standardError = out
        p.standardInput = FileHandle.nullDevice
        do { try p.run() } catch { return .unknown }
        let deadline = Date().addingTimeInterval(10)
        while p.isRunning && Date() < deadline { Thread.sleep(forTimeInterval: 0.05) }
        if p.isRunning { p.terminate(); return .unknown }
        let text = String(decoding: out.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        return ChatGPTPlan.classify(exitCode: p.terminationStatus, output: text)
    }
}

/// The option row: toggle, one-line explanation, detected state.
struct ChatGPTPlanRow: View {
    @ObservedObject var state: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Toggle(isOn: Binding(get: { state.useChatGPTPlan }, set: { state.setUseChatGPTPlan($0) })) {
                Text("Use my ChatGPT plan")
            }
            .disabled(!state.useChatGPTPlan && !state.chatgptSignIn.usable)
            .accessibilityHint(ChatGPTPlan.explainer)
            Text(ChatGPTPlan.explainer).font(T.callout).foregroundStyle(P.ink2)
                .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 6) {
                Image(systemName: state.chatgptSignIn.usable ? "checkmark.circle.fill" : "info.circle")
                    .foregroundStyle(state.chatgptSignIn.usable ? P.landed : P.ink3).font(.system(size: 11))
                Text(state.chatgptSignIn.summary).font(T.caption).foregroundStyle(P.ink3)
                Button("Check again") { state.checkChatGPTPlan() }.buttonStyle(LinkButton())
            }
        }
        .onAppear { if state.chatgptSignIn == .unchecked { state.checkChatGPTPlan() } }
    }
}
