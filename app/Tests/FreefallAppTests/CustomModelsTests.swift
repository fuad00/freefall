import Foundation
import Testing
import FreefallCore
@testable import FreefallApp

@MainActor @Test func customModelsAreIndependent() throws {
    let name = "ai.freefall.test.\(UUID())"
    let store = try #require(UserDefaults(suiteName: name))
    defer { store.removePersistentDomain(forName: name) }
    store.set(CustomServer.name, forKey: "provider")
    let state = AppState(store: store)
    state.applyBrainSettings = {}
    let model = try #require(CustomServer(service: .llm, endpoint: "https://vision.example/v1", model: "vision/x"))
    let speech = try #require(CustomServer(service: .stt, endpoint: "http://speech.example:9000/asr", model: "voice/y"))
    var vault: [String: String] = [model.account: "old"]
    state.brainKeys = { _ in vault }
    #expect(state.saveServer(model, key: "", remove: false))
    #expect(state.keyReader()() == [CustomServer.modelKey: "old"])
    #expect(state.brainArguments.contains("disabled"))
    #expect(state.saveServer(speech, key: "second", remove: false, saveKey: { vault[$1] = $0; return true }))
    #expect(state.keyReader()() == [CustomServer.modelKey: "old", CustomServer.speechKey: "second"])
    #expect(state.providerSpec == "openai-compatible:vision/x")
    #expect(state.brainArguments.contains("remote-stt:voice/y"))
    #expect(state.shownRecipients == ["vision.example", "http://speech.example:9000"])
    #expect(state.customEnvironment["FREEFALL_REMOTE_STT_BASE_URL"] == speech.baseURL)
    #expect(state.customEnvironment["FREEFALL_OPENAI_COMPATIBLE_BASE_URL"] == model.baseURL)
    #expect(state.customEnvironment["FREEFALL_REMOTE_STT_ALLOW_HTTP"] == speech.baseURL)
    #expect(!String(describing: store.persistentDomain(forName: name)).contains("second"))
    let other = try #require(CustomServer(service: .llm, endpoint: "https://different.example/v1", model: "z"))
    #expect(!state.saveServer(other, key: "new", remove: false, saveKey: { _, _ in false }))
    #expect(state.customLLM == model)
    #expect(state.saveServer(other, key: "", remove: false))
    #expect(state.keyReader()() == [CustomServer.speechKey: "second"])
    #expect(state.saveServer(speech, key: "", remove: true, deleteKey: { vault.removeValue(forKey: $0) != nil }))
    #expect(state.keyReader()().isEmpty)
    let reloaded = AppState(store: store)
    #expect(reloaded.customLLM == other && reloaded.customSTT == speech)
    #expect(reloaded.providerSpec == "openai-compatible:z")
    reloaded.voiceLocal = true
    #expect(reloaded.shownRecipients == ["different.example"])
    #expect(reloaded.brainArguments.contains("whisper-local"))
    #expect(reloaded.customEnvironment["FREEFALL_REMOTE_STT_BASE_URL"] == nil)
    reloaded.provider = "Demo"
    #expect(reloaded.customEnvironment.isEmpty)
}

@MainActor @Test func customModelsRequireConsentAndAnAppManagedBrain() throws {
    let state = onboardingState()
    state.provider = CustomServer.name
    state.customLLM = try #require(CustomServer(service: .llm, endpoint: "https://server.example/v1", model: "x"))
    state.consent = Disclosure.Consent(accepted: [])
    var starts = 0
    state.ensureBrain = { _, done in
        starts += 1
        done(.alreadyRunning)
    }
    state.connect()
    #expect(state.needsDisclosure && starts == 0)
    #expect(state.disclosureText.contains("server.example"))
    state.consent.accept(state.shownRecipients)
    state.autoStartBrain = false
    state.connect()
    #expect(starts == 0 && state.session == nil)
    state.autoStartBrain = true
    state.connect()
    #expect(starts == 1 && state.session == nil)
}

@MainActor @Test func customPlannerAndLocalGigaAMSurviveRestart() throws {
    let name = "ai.freefall.test.\(UUID())"
    let store = try #require(UserDefaults(suiteName: name))
    defer { store.removePersistentDomain(forName: name) }
    store.set(CustomServer.name, forKey: "provider")
    store.set("gigaam:v4", forKey: "speechModel")
    let llm = try #require(CustomServer(service: .llm, endpoint: "https://vision.example/v1", model: "vision"))
    llm.persist(in: store)
    let state = AppState(store: store)
    #expect(state.providerSpec == "openai-compatible:vision")
    #expect(state.voiceKeptLocal)
    #expect(state.brainArguments.contains("gigaam:v4"))
    #expect(!state.brainArguments.contains("disabled"))
    #expect(state.keyAccountsForBrain == [llm.account])
    #expect(state.shownRecipients == ["vision.example"])
}
