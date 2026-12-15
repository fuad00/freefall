import Testing
@testable import FreefallApp

struct HandsFreeStartTests {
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
