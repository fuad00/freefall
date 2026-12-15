import Foundation
import Testing
@testable import FreefallApp

@MainActor
@Test func textRecognitionIsOnByDefaultAndPersists() {
    let suite = "ai.freefall.app.text-recognition-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    let state = AppState(store: store)
    #expect(state.textRecognitionEnabled)
    state.textRecognitionEnabled = false
    #expect(store.object(forKey: "textRecognition") as? Bool == false)
    #expect(!AppState(store: store).textRecognitionEnabled)
    state.textRecognitionEnabled = true
    #expect(AppState(store: store).textRecognitionEnabled)
}

@MainActor
@Test func localAndCustomPreserveIndependentModels() {
    let suite = "ai.freefall.app.ollama-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    defer { store.removePersistentDomain(forName: suite) }
    store.set("Custom", forKey: "provider")
    store.set("server-model", forKey: "model")
    store.set("https://example.com/v1", forKey: "compatibleURL")
    let state = AppState(store: store)
    state.selectProvider("Local")
    #expect(state.usesLocalVoice)
    state.model = "qwen3-vl:4b"
    state.selectProvider("Custom")
    #expect(state.model == "server-model")
    #expect(state.compatibleURL == "https://example.com/v1")
    state.selectProvider("Local")
    #expect(state.model == "qwen3-vl:4b")
}
