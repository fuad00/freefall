import FreefallClient
import FreefallCore
import SwiftUI

/// Only query a saved or explicitly submitted endpoint, never a partial URL while typing.
struct CustomModelPicker: View {
    @ObservedObject var state: AppState
    var onboarding = false
    @State private var draft = ""
    @State private var models: [String] = []
    @State private var note = ""
    @State private var loading = false
    @State private var confirmChange = false

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Text("Base URL").fixedSize()
                TextField("https://server/v1", text: $draft).labelsHidden()
                    .textFieldStyle(.roundedBorder).onSubmit(apply)
                Button(draft == state.compatibleURL ? "Refresh" : "Apply", action: apply)
                    .disabled(BrainLaunch.compatibleURL(draft) == nil)
            }
            HStack {
                Menu {
                    ForEach(models, id: \.self) { id in
                        Button(id) {
                            state.model = id
                            if !onboarding { state.brainSettingsChanged() }
                        }
                    }
                } label: {
                    Text(loading ? "Loading…" : "Models (\(models.count))")
                }.frame(width: 122).disabled(models.isEmpty || draft != state.compatibleURL)
                Text(!models.isEmpty && !models.contains(state.model) ? "Current ID missing. Choose a vision model." : note).font(T.caption).foregroundStyle(P.ink2).lineLimit(2)
            }
        }
        .alert("Use saved API key at this address?", isPresented: $confirmChange) {
            Button("Cancel", role: .cancel) {}
            Button("Use saved key") { commit() }
        } message: {
            Text("Freefall will send your Custom key to " + draft + " to list models and process tasks.")
        }
        .onAppear { draft = state.compatibleURL }
        .task(id: state.catalogRevision) { await load() }
    }

    private func apply() {
        guard let url = BrainLaunch.compatibleURL(draft) else { return }
        if url != state.compatibleURL && KeychainStore.has(account: "OPENAI_COMPATIBLE_API_KEY") {
            confirmChange = true
        } else {
            commit()
        }
    }

    private func commit() {
        guard let url = BrainLaunch.compatibleURL(draft) else { return }
        let changed = state.compatibleURL != url
        draft = url
        state.compatibleURL = url
        state.catalogRevision = UUID()
        if changed && !onboarding && !state.model.isEmpty { state.brainSettingsChanged() }
    }

    @MainActor private func load() async {
        let base = state.compatibleURL
        models = []
        note = "Enter a base URL including /v1."
        guard BrainLaunch.compatibleURL(base) != nil else { return }
        let key = KeychainStore.read(account: "OPENAI_COMPATIBLE_API_KEY")
        guard let request = CustomModels.request(base: base, key: key) else { return }
        loading = true
        note = ""
        defer { if !Task.isCancelled { loading = false } }
        do {
            let ids = try await CustomModels.fetch(request)
            guard !Task.isCancelled, state.provider == "Custom", state.compatibleURL == base else { return }
            models = ids
            if state.model.isEmpty, let first = ids.first {
                state.model = first
                if !onboarding { state.brainSettingsChanged() }
            }
            if ids.isEmpty { note = "No models returned. Enter an ID manually." }
            else { note = "Choose a vision model or enter its ID above." }
        } catch {
            guard !Task.isCancelled else { return }
            note = (error as NSError).domain == "CustomModels" ? error.localizedDescription : "Cannot load models. Enter an ID manually."
        }
    }
}

/// Discover installed models without reading or forwarding the Custom API key.
struct OllamaModelPicker: View {
    @ObservedObject var state: AppState
    @State private var models: [String] = []
    @State private var status = "Loading…"
    @State private var revision = UUID()

    var body: some View {
        LabeledContent("Ollama") {
            HStack {
                Menu(models.isEmpty ? status : state.model) {
                    ForEach(models, id: \.self) { id in
                        Button(id) {
                            guard state.provider == "Local", state.model != id else { return }
                            state.model = id
                            state.brainSettingsChanged()
                        }
                    }
                }.disabled(models.isEmpty)
                Button("Refresh") { revision = UUID() }
            }
        }
        .task(id: revision) {
            let base = state.localBaseURL ?? "http://localhost:11434/v1"
            guard let request = CustomModels.request(base: base, key: nil) else {
                status = "Check Ollama URL"
                return
            }
            let ids = try? await CustomModels.fetch(request)
            guard !Task.isCancelled else { return }
            models = ids ?? []
            status = ids == nil ? "Ollama unavailable" : "No models installed"
        }
    }
}
