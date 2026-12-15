import Foundation
import Testing
@testable import FreefallApp

struct HandsFreeStartTests {
    @Test func permissionPromptCannotBeBypassedByReconnect() {
        let request = HandsFreeState.authorizing(UUID())
        #expect(request.pending)
        #expect(!request.awaitingConnection)
        #expect(request.reconnecting(eligible: true) == request)
        #expect(request.reconnecting(eligible: false) == .off)
        #expect(request != .authorizing(UUID()))
        #expect(HandsFreeState.requested.awaitingConnection)
        #expect(HandsFreeState.suspended.awaitingConnection)
    }

    @Test func requiresCurrentLocalSession() {
        func action(_ status: ConnectionStatus, session: Bool = true, stopped: Bool = false,
                    owned: Bool = true, matches: Bool = true) -> HandsFreeStart {
            HandsFreeStart.action(status: status, hasSession: session, stopped: stopped, owned: owned, matches: matches)
        }
        #expect(action(.off, session: false) == .reconnect)
        #expect(action(.unreachable("offline")) == .reconnect)
        #expect(action(.connecting, session: false) == .wait)
        #expect(action(.connected, stopped: true) == .reconnect)
        #expect(action(.connected, owned: false) == .reconnect)
        #expect(action(.connected, matches: false) == .reconnect)
        #expect(action(.connected, session: false) == .reconnect)
        #expect(action(.connected) == .start)
    }
}

extension HandsFreeStartTests {
    @Test func onlyAnEnabledMicResumesAfterModeChanges() {
        let active = HandsFreeState.active.reconnecting(eligible: true)
        #expect(active == .suspended)
        #expect(active.pending)
        #expect(active.reconnecting(eligible: true).pending)
        #expect(active.afterFailure.reconnecting(eligible: true).pending)
        #expect(!HandsFreeState.off.reconnecting(eligible: true).pending)
        #expect(!HandsFreeState.requested.afterFailure.reconnecting(eligible: true).pending)
        #expect(active.reconnecting(eligible: false) == .off)
    }
}
