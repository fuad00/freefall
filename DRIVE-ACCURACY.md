# Reviewed Drive actions

For the macOS client with an OpenAI-compatible planner, Freefall checks each
proposed action before sending input. The ordinary safety gate, foreground
check and client-side re-read still run.

## Target selection

- The planner receives up to `element_budget` rows (default 40). Larger tables
  are ranked by task, focus and recently used IDs. A new table invalidates
  the history of IDs. The full table stays available for validation.
- For a visible list with repeated, individually labelled controls, a named
  bulk close, dismiss or remove request can be bound to the original owners.
  This path recognizes English and Russian operation words and whole-word
  matches in visible labels. It does not check application names or domains.
  A model must approve the selected and retained labels against the task
  and screen before the first press. Each press is reviewed separately.
- The next control is resolved from the latest table, working from the end
  of the original list. After each press, a fresh table must show exactly
  the expected surviving labels. An unexpected change stops further input.
  An empty list alone cannot prove success if the window disappeared.
- Duplicate or missing labels, off-screen items and truncated tables limit
  which groups can be recognized. The ordinary planner handles requests
  that do not match a unique group. It may use visual pointing when the
  accessibility tree has no matching control.
- In Settings, on-device text recognition can supplement sparse tables
  (fewer than ten app elements). Recognized labels go to the selected model
  like other UI text. Do not treat a label as proof of an underlying URL.

## Limits

The default task budget is 30 planner turns and 180 seconds. Reviewed Drive
allows up to six additional replans for stale layouts, inside the same time
limit. Three consecutive turns without progress stop the run. A refused
background shortcut also counts toward the idle limit. Existing tighter
guards can stop a task sooner. The global time limit still applies while
waiting for the model.

## Regression check

Run `python -m pytest tests/test_drive_review.py tests/test_brain.py tests/test_elements.py`
and `cd app && swift test`. The simulated list tests use a fake notification
inbox and a websocket. They exercise changing IDs, wrong removals,
premature completion, ambiguous selections, and the replan budget.

For a live check, use a disposable profile, synthetic control pages and
two interleaved target pages. Start with a control selected. Compare both
membership and order before and after, count confirmation requests, and
require a completed task. Reset to a fresh profile for every run. A success
on this layout does not establish performance for other layouts.

## Switching between the local and server models

Use Settings → Models → Local for Ollama. Start Ollama and pull a vision
model, such as `ollama pull qwen3-vl:4b-instruct` or `ollama pull qwen3-vl:8b-instruct`.
Use explicit Instruct tags. Thinking variants can exhaust the short action
review budget before returning an answer even when thinking is disabled.
Refresh the list after installing a model. You can also type its ID and
press Return. The default Ollama endpoint is `http://localhost:11434/v1`.
Qwen3-VL coordinates are interpreted on a 0–1000 grid.

Choose Custom to restore the previous server URL and model. The two
providers remember their last models separately. Both use local GigaAM
speech recognition, the local decider and the installed Deixis pointer.
The Local picker and planner do not use the saved Custom API key.
