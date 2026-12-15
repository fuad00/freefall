# Drive integration on macOS

Build from the experiment/drive-prs checkout with an editable Python install in .venv.
Run `FREEFALL_WORKTREE_BRAIN=1 app/scripts/bundle.sh` from the checkout root.
The signed app records the checkout path. Keep that directory and its virtual environment
in place for the lifetime of the installation.

Custom uses the configured model endpoint for planning and GigaAM-Dev for Russian
speech. Numbered labels require a target app and its accessibility table.
The exact command “Открой вкладку Wi-Fi в системных настройках” opens the macOS
pane in unrestricted Drive sessions without a model call. It does not change Wi-Fi.

## Optional local click grounding

The app checks for three paths under `~/Library/Application Support/Freefall/Deixis/`
when starting its managed brain.

- `Deixis-0.8B-Q8_0.gguf`
- `mmproj-Deixis-0.8B-F16.gguf`
- `runtime/llama-mtmd-cli` with its adjacent runtime libraries

Tested with [Deixis weights](https://huggingface.co/eschatialabs/Deixis-0.8B-GGUF/tree/cc56253edcfc1fadc0c24ee3b78575d95b44caf2)
and the [llama.cpp b12977 macOS arm64 release](https://github.com/ggml-org/llama.cpp/releases/tag/b12977).
The runtime is private to Freefall. No llama-server is required.
When the planner requests a point, the CLI reads a temporary screenshot and a target
description. A changed frame cancels the click. This local step does not replace the
planner, which still receives screenshots for ordinary model-driven tasks.
