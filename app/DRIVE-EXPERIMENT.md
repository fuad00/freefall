# Drive integration on macOS

Build from the experiment/drive-prs checkout with an editable Python install in .venv.
Run `FREEFALL_WORKTREE_BRAIN=1 app/scripts/bundle.sh` from the checkout root.
The signed app records the checkout path. Keep that directory and its virtual environment
in place for the lifetime of the installation.

Custom uses the configured model endpoint for planning and GigaAM-Dev for Russian
speech. Numbered labels require a target app and its accessibility table.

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

## Diagnosing Drive actions

For planned Drive tasks with a Custom endpoint, Freefall sends the proposed action
and screenshot to the configured model for a second, read-only decision. Clicks
include a marked crop. A model can approve a wrong target, so the client also checks
the active app, the brain waits for a fresh frame after input and a repeated click
within 12 pixels on both axes is withheld for replanning. A click with no visible
effect can stop a task even when it was meant only to set keyboard focus.
An inferred destination may show a confirmation prompt. Explicit instant commands
and direct client commands have their own execution paths.

The review records turn, frame number, verb, source, decision and duration in
`~/Library/Logs/Freefall/brain.log`. The review line excludes screenshots, task
text, typed content and keys. Other log lines may contain application errors.

Run `.venv/bin/python scripts/drive_probe.py` with the local brain running on
port 8765. Individual scenarios can be selected, e.g.
`.venv/bin/python scripts/drive_probe.py switch alternate blocked stale`.
This diagnostic is a separate WebSocket session that sends generated images
and tasks to the configured model. It simulates commands in memory and never
posts OS input. The audio case uses macOS Milena and the configured speech
recognizer. The probe has a simplified screen model and rejects unmodeled
actions. Check the printed trace as well as the result code. The local control
socket requires a single client, so avoid other control requests during a probe.

On Macs with Homebrew Tesseract and English data, consecutive clicks in
a row or column also check for disappearing words from the request using
local OCR. This optional veto can miss labels or block a legitimate click.
Without OCR the model review and repeated-coordinate checks still run.
