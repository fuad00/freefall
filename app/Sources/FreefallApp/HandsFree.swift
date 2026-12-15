import AVFoundation
import FreefallClient
import FreefallCore
import SwiftUI

struct HandsFreeToggle: View {
    @ObservedObject var state: AppState

    var body: some View {
        Toggle(isOn: Binding(get: { state.handsFree || state.handsFreePending }, set: state.setHandsFree)) {
            VStack(alignment: .leading, spacing: 3) {
                Label(state.handsFreePending ? "Подключение…" : "Слушать без клавиш", systemImage: state.handsFree ? "mic.fill" : "mic")
                    .font(T.label)
                Text(state.handsFreeNote ?? "После паузы любая фраза рядом станет командой. Текст получит ваш сервер.")
                    .font(T.caption).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
            }
        }
        .toggleStyle(.switch).controlSize(.small)
    }
}

enum HandsFreeStart: Equatable {
    case wait, reconnect, start

    static func action(status: ConnectionStatus, hasSession: Bool, stopped: Bool,
                       owned: Bool, matches: Bool) -> Self {
        if status == .connecting { return .wait }
        if status == .connected && hasSession && !stopped && owned && matches { return .start }
        return .reconnect
    }
}

extension AppState {
    func setHandsFree(_ on: Bool) {
        handsFreeNote = nil
        if !on {
            handsFreePending = false
            guard handsFree else { return }
            handsFree = false
            micGeneration = UUID()
            mic.stop()
            detector = PhraseDetector()
            echoFrames = 0
            return
        }
        guard !handsFree, !handsFreePending else { return }
        guard provider == "Custom", autoStartBrain, BrainLaunch.localEndpoint(brainURL) != nil else {
            handsFreeNote = "В Models выберите Custom и включите автозапуск локального Brain."
            return
        }
        guard !live, !listening else {
            handsFreeNote = "Сначала завершите текущую запись."
            return
        }
        guard disclosureAccepted else {
            needsDisclosure = true
            showDisclosure()
            return
        }
        switch HandsFreeStart.action(status: status, hasSession: session != nil,
                                     stopped: session?.stopped == true, owned: localVoiceSession,
                                     matches: brain.running && brain.spec == providerSpec) {
        case .wait: handsFreePending = true
        case .reconnect: connect(forHandsFree: true)
        case .start: beginHandsFree()
        }
    }

    /// One attempt only. An external brain must never receive continuous microphone audio.
    func beginHandsFree() {
        guard status == .connected, provider == "Custom", disclosureAccepted, !live, !listening,
              autoStartBrain, BrainLaunch.localEndpoint(brainURL) != nil,
              localVoiceSession, brain.running, brain.spec == providerSpec, session?.stopped == false else {
            handsFreeNote = "Нужен Brain, запущенный самим Freefall. Проверьте адрес и порт в Models."
            return
        }
        guard MicStreamer.permission == .authorized else {
            handsFreeNote = "Разрешите доступ к микрофону в настройках macOS."
            return
        }
        let root = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/Freefall/GigaAM-Dev")
        guard FileManager.default.isExecutableFile(atPath: root.appendingPathComponent("transcribe-cli").path),
              FileManager.default.isReadableFile(atPath: root.appendingPathComponent("GigaAM-Dev-Q8_0.gguf").path) else {
            handsFreeNote = "Установите GigaAM-Dev через scripts/install-gigaam-dev.sh."
            return
        }
        let generation = UUID()
        micGeneration = generation
        mic.onLevel = nil
        mic.onChunk = { [weak self] chunk in
            DispatchQueue.main.async {
                guard let self, self.handsFree, self.micGeneration == generation else { return }
                self.receiveHandsFree(chunk)
            }
        }
        do {
            try mic.start()
            handsFree = true
        } catch {
            handsFreeNote = "Не удалось открыть микрофон."
        }
    }

    private func receiveHandsFree(_ chunk: Data) {
        guard localVoiceSession, let session, !session.stopped, status == .connected, provider == "Custom",
              brain.running, disclosureAccepted else { setHandsFree(false); return }
        // Suppress our own spoken replies, including their trailing room echo.
        if (session.speaker as? SystemSpeech)?.isSpeaking == true || session.busy ||
            label == .thinking || label == .working || label == .waiting || label == .paused {
            detector = PhraseDetector()
            echoFrames = 12
            return
        }
        if echoFrames > 0 { echoFrames -= 1; return }
        guard let pcm = detector.push(chunk) else { return }
        audioSeq &+= 1
        session.sendAudio(pcm, seq: audioSeq)
        session.endAudio()
    }
}
