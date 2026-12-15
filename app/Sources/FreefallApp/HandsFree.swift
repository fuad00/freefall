import AVFoundation
import FreefallClient
import FreefallCore
import SwiftUI

struct HandsFreeToggle: View {
    @ObservedObject var state: AppState

    var body: some View {
        Toggle(isOn: Binding(get: { state.handsFree }, set: state.setHandsFree)) {
            VStack(alignment: .leading, spacing: 3) {
                Label("Слушать без клавиш", systemImage: state.handsFree ? "mic.fill" : "mic")
                    .font(T.label)
                Text(state.handsFreeNote ?? "После паузы любая фраза рядом станет командой. Текст получит ваш сервер.")
                    .font(T.caption).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
            }
        }
        .toggleStyle(.switch).controlSize(.small)
    }
}

extension AppState {
    func setHandsFree(_ on: Bool) {
        handsFreeNote = nil
        guard on != handsFree else { return }
        if !on {
            handsFree = false
            micGeneration = UUID()
            mic.stop()
            detector = PhraseDetector()
            echoFrames = 0
            return
        }
        guard provider == "Custom", !live, !listening, status == .connected,
              disclosureAccepted, localVoiceSession, brain.running, brain.spec == providerSpec,
              autoStartBrain, BrainLaunch.localEndpoint(brainURL) != nil,
              let session, !session.stopped else {
            handsFreeNote = "Нужно активное подключение к локальному Brain с Custom. После остановки нажмите ⌃Space."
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
