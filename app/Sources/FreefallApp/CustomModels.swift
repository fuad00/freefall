import Foundation
import FreefallClient
import FreefallCore

extension AppState {
    var activeServers: [CustomServer] {
        guard isCustom else { return [] }
        return [customLLM, voiceKeptLocal ? nil : customSTT].compactMap { $0 }
    }

    var customEnvironment: [String: String] {
        guard isCustom else { return [:] }
        var env: [String: String] = [:]
        for service in activeServers { env.merge(service.environment) { _, value in value } }
        return env
    }

    /// Capture an immutable mapping before the launch queue reads the Keychain.
    func keyReader() -> () -> [String: String] {
        let read = brainKeys
        let accounts = keyAccountsForBrain
        let names = Dictionary(uniqueKeysWithValues: activeServers.map { ($0.account, $0.service.key) })
        return {
            let values = read(accounts)
            var keys: [String: String] = [:]
            for account in accounts { keys[names[account] ?? account] = values[account] }
            return keys
        }
    }

    func saveServer(_ server: CustomServer, key: String, remove: Bool,
                    saveKey: (String, String) -> Bool = KeychainStore.save,
                    deleteKey: (String) -> Bool = KeychainStore.delete) -> Bool {
        let account = server.account
        if remove {
            guard deleteKey(account) else { return false }
        } else if !key.isEmpty {
            guard saveKey(key, account) else { return false }
        }
        AppState.keyPresence.clear()
        server.persist(in: defaults)
        switch server.service {
        case .llm:
            customLLM = server
            if isCustom { model = server.model }
        case .stt: customSTT = server
        }
        guard isCustom, customLLM != nil else { return true }
        if live { setLive(false) }
        if session == nil && !brain.running && onboarded {
            connect()
        } else {
            applyBrainSettings()
        }
        return true
    }
}
