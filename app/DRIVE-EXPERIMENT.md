# Drive integration on macOS

Build from the experiment/drive-prs checkout with an editable Python install in .venv.
Run `FREEFALL_WORKTREE_BRAIN=1 app/scripts/bundle.sh` from the checkout root.
The signed app records the checkout path. Keep that directory and its virtual environment
in place for the lifetime of the installation.

Custom uses the configured model endpoint for planning and GigaAM-Dev for Russian
speech. In whole-screen Drive the app provides the active window's visible Accessibility
controls and Dock items to the configured endpoint. Window changes invalidate
previous element actions. The planner sees text IDs alongside unmarked images
so small controls remain visible. Duplicate controls can require an additional
visual check by the configured model. Private capture stays bound to its app.

## Optional local click grounding

The app looks for a complete model and projector pair plus the runtime under `~/Library/Application Support/Freefall/Deixis/`
when starting its managed brain.

- `Deixis-4B-Q8_0.gguf` and `mmproj-Deixis-4B-F16.gguf` (preferred)
- `Deixis-0.8B-Q8_0.gguf` and `mmproj-Deixis-0.8B-F16.gguf`
- `runtime/llama-mtmd-cli` with its adjacent runtime libraries

Tested with [4B](https://huggingface.co/eschatialabs/Deixis-4B-GGUF/tree/f762719e47b40ef8592253e39c41ca83be43b8e7), [0.8B](https://huggingface.co/eschatialabs/Deixis-0.8B-GGUF/tree/cc56253edcfc1fadc0c24ee3b78575d95b44caf2)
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

For repeated controls with distinguishable enclosing labels, Custom Drive can
ask the configured endpoint once to identify a batch removal by its original
positions. The response is data only. The planner still proposes each action
and the usual review and gate run on each step. After the layout changes,
the selected owners must still match, even when their element numbers change.
Changed or repeated labels can cause an early stop. This does not identify
hidden items or establish the contents of pages behind a visible title.
