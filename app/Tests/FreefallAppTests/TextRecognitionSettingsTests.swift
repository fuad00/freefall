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
