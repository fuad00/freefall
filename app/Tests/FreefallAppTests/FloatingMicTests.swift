import Foundation
import FreefallClient
@testable import FreefallCore
import Testing
@testable import FreefallApp

@MainActor @Test func turningOffBeforePermissionArrivesKeepsTheMicClosed() async throws {
    let state = onboardingState()
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: false)))
    state.session = ClientSession(config: SessionConfig())
    state.status = .connected
    var permission: ((Bool) -> Void)?
    var starts = 0
    state.requestFloatingMicAccess = { permission = $0 }
    state.startFloatingMicInput = { starts += 1 }
    state.toggleFloatingMic()
    #expect(permission == nil && !state.floatingRequested)
    state.supportsHandsFree = true
    state.toggleFloatingMic()
    #expect(state.floatingRequested && !state.listening)
    state.stopFloatingMic()
    permission?(true)
    await withCheckedContinuation { finished in DispatchQueue.main.async { finished.resume() } }
    #expect(starts == 0 && !state.listening && !state.floatingRequested)

    state.toggleFloatingMic()
    permission?(true)
    await withCheckedContinuation { finished in DispatchQueue.main.async { finished.resume() } }
    #expect(starts == 1 && state.listening && state.floatingMicLabel == "Mic on")
    state.stopListening()  // A push-to-talk key release belongs to another input mode.
    #expect(state.listening)
    state.stopFloatingMic()
    #expect(!state.listening && state.floatingMicLabel == "Mic off")
}

@MainActor @Test func changingModeWhileHandsFreeIsArmedClosesTheMicAndReconnects() async {
    let state = onboardingState()
    state.mode = .dryRun
    state.autoStartBrain = true
    state.brainURL = "ws://127.0.0.1:8765/v1/session"
    state.supportsHandsFree = true
    state.session = ClientSession(config: SessionConfig())
    state.status = .connected
    var connects = 0
    var starts = 0
    state.ensureBrain = { _, _ in connects += 1 }
    state.requestFloatingMicAccess = { $0(true) }
    state.startFloatingMicInput = { starts += 1 }
    state.toggleFloatingMic()
    await withCheckedContinuation { done in DispatchQueue.main.async { done.resume() } }
    #expect(state.listening && starts == 1)

    state.mode = .guide
    #expect(!state.floatingRequested && !state.listening)
    #expect(connects == 1 && state.status == .connecting)
    #expect(starts == 1)
}

@MainActor @Test(arguments: ["ready", "cancel", "change mode", "failed"])
func clickingTheFloatingMicWhileDisconnectedConnectsOnceAndWaitsForReadiness(_ outcome: String) async {
    let state = onboardingState()
    state.mode = .dryRun
    state.autoStartBrain = true
    state.brainURL = "ws://127.0.0.1:8765/v1/session"
    var connects = 0
    var finish: ((BrainProcess.Outcome) -> Void)?
    var starts = 0
    state.ensureBrain = { _, done in connects += 1; finish = done }
    state.requestFloatingMicAccess = { $0(true) }
    state.startFloatingMicInput = { starts += 1 }

    state.toggleFloatingMic()
    #expect(connects == 1 && state.status == .connecting)
    #expect(state.floatingMicLabel == "Connecting" && starts == 0)
    if outcome == "failed" {
        finish?(.failed("Test service unavailable"))
        #expect(!state.floatingRequested && !state.listening)
        #expect(state.floatingMicProblem == "Test service unavailable")
        return
    }
    if outcome == "cancel" { state.toggleFloatingMic() }
    if outcome == "change mode" { state.mode = .guide }
    let session = ClientSession(config: SessionConfig())
    state.session = session
    state.wire(session)
    session.events.connected(SessionCreated(handsfree: true, session: "test"))
    await withCheckedContinuation { done in DispatchQueue.main.async { done.resume() } }
    let oldSession = ClientSession(config: SessionConfig())
    state.wire(oldSession)
    oldSession.events.error(ErrorEvent(code: "handsfree", message: "Obsolete session"))
    #expect(starts == (outcome == "ready" ? 1 : 0))
    #expect(state.listening == (outcome == "ready"))
    #expect(state.floatingMicProblem == nil)
    #expect(connects == 1)
    state.stopFloatingMic()
}

@MainActor @Test(arguments: ["accepted", "denied", "cancelled", "remote", "changed", "stop"])
func customLiveUsesOnlyTheLocalHandsFreeSession(_ outcome: String) async throws {
    let state = onboardingState()
    state.provider = CustomServer.name
    state.customLLM = try #require(CustomServer(service: .llm, endpoint: "https://vision.example/v1", model: "vision"))
    state.speechModel = LocalSpeechModel.gigaAM.id
    state.consent = Disclosure.Consent(accepted: Set(state.shownRecipients))
    state.status = .connecting
    let s = ClientSession(config: SessionConfig())
    state.session = s
    state.wire(s)
    var permission: ((Bool) -> Void)?
    var starts = 0
    var panels = 0
    state.requestFloatingMicAccess = { permission = $0 }
    state.startFloatingMicInput = { starts += 1 }
    state.showFloatingMic = { panels += 1 }
    state.setLive(true)
    state.setLive(true)
    #expect(state.liveSwitchOn && !state.live && !state.listening && panels == 1)
    s.events.connected(SessionCreated(handsfree: true, session: "test", voice_local: outcome != "remote"))
    if outcome == "remote" { #expect(permission == nil) }
    if outcome == "cancelled" { state.setLive(false) }
    permission?(outcome != "denied")
    await withCheckedContinuation { done in DispatchQueue.main.async { done.resume() } }
    let started = ["accepted", "changed", "stop"].contains(outcome)
    #expect(state.listening == started && state.liveSwitchOn == started)
    #expect(starts == (started ? 1 : 0))
    #expect(!state.live)
    if outcome == "changed" { state.provider = "Local" }
    else if outcome == "stop" { s.events.emergencyStop() }
    else { state.setLive(false) }
    #expect(!state.liveSwitchOn && !state.floatingRequested && !state.listening)
}

@MainActor @Test func customLiveNeverFallsBackToRemoteSpeech() {
    let state = onboardingState()
    state.provider = CustomServer.name
    state.requestFloatingMicAccess = { _ in Issue.record("Unexpected microphone request") }
    state.setLive(true)
    #expect(!state.liveSwitchOn && !state.live && !state.floatingRequested)
}
