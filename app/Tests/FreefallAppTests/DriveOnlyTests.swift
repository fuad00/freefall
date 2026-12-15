import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

struct DriveOnlyTests {
    @Test func everyVisibleProviderNeedsConsentAndUsesDrive() throws {
        #expect(AppState.driveProviders.contains { $0.name == "Custom" })
        for provider in AppState.driveProviders {
            #expect(!provider.scripted)
            #expect(AppState.driveConfiguration(provider: provider.name, consent: false) == nil)
            let config = try #require(AppState.driveConfiguration(provider: provider.name, consent: true))
            #expect(config.mode == .drive)
            #expect(config.driveConsent)
            #expect(config.interruptsOnInput)
        }
    }

    @Test func noScriptOrUnknownProviderCanDrive() {
        #expect(AppState.driveConfiguration(provider: "Demo", consent: true) == nil)
        #expect(AppState.driveConfiguration(provider: "unknown", consent: true) == nil)
    }
}
