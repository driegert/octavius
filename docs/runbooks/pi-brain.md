# pi brain

Read this before touching `pi_brain.py`, `pi_tools_server.py`, the pi launcher/profile, pi failover, cache warming, the agent model menu, or the confirm relay. Design and history: `docs/pi-backend-design.md`.

## What it is

Opt-in via `OCTAVIUS_BRAIN=pi` (default `native`); **live since 2026-10-31** (`OCTAVIUS_BRAIN=pi` in `~/.config/octavius/env`; roll back by setting `native` and restarting).

- Voice and text turns run on a long-lived `pi --mode rpc` process per conversation, launched through `pi_harness/scripts/pi-octavius` (the `octavius` profile: email/calendar/vault/vikunja/web tools direct, `scholar` as the only subagent).
- `pi_brain.stream_pi_turn` has `stream_agent_turn`'s contract; `run_turn` picks one per turn (`pi_brain.wants_pi`). Image turns, vision threads, item chat and file turns stay native.
- SQLite stays authoritative. When a conversation's process is gone (restart, reap, load), the next one reopens its saved pi session, see "Reopening a session"; without a usable one it is seeded with a compact transcript of the in-memory `Conversation` (20 messages, 6000 characters).
- pi has no round cap, so `pi_brain` counts `turn_end` per reply: at `OCTAVIUS_PI_STEER_ROUND` (15) it steers pi to answer now, at `OCTAVIUS_PI_MAX_ROUNDS` (20) it stops the turn with an apology. The count resets with every message; it is not a limit on the conversation. `OCTAVIUS_MAX_TOOL_ROUNDS` (7) caps only the native agent.
- A steer can cross the final answer; pi would deliver it afterwards and answer twice. So once a steered turn has an answer, `pi_brain` stops the run. Every abort sends `clear_queue` first, because pi carries on with queued messages after a bare `abort`.
- pi compacts by itself near the model's context window (`contextWindow` − 16384), after an answer or before acknowledging a prompt. While it does, the silence and acknowledgement limits are off, `OCTAVIUS_PI_COMPACTION_TIMEOUT_S` (300) applies, and the client shows "Tidying up the conversation...".
- Processes are reaped after `OCTAVIUS_PI_IDLE_REAP_S` (4 h), killed on reset, load and shutdown, and re-keyed on `restore_session`.
- pi never gets `OCTAVIUS_*` env vars (`child_env` strips them).

## Privacy guard and confirmations

- Vikunja writes are **not** confirmed (since 2026-10-31): pi_harness `octavius-guard.ts` refuses description replacement and over-long writes, and the profile exposes no delete tool.
- The confirm relay stays for any extension that asks: an RPC `confirm` is spoken, sent as `confirm_request` + `audio_done`, and Dave's next transcript or `text_input` answers it (`_spawn_turn`; opening the mic then is not a barge-in). Timeout `OCTAVIUS_PI_CONFIRM_TIMEOUT_S` (55).
- A process seeded from history is marked private for the guard when the conversation read private data earlier (`conversation_read_private` over `tool_calls`, using pi_harness's `private-data.json` beside the launcher, fail closed; the seed carries `TAINT_MARKER`), because the replayed transcript has no tool results the guard could see.
- Reader documents do not taint (Dave's choice), and a Reader chat turn carries no memory block — see [reader.md](reader.md).

## Cache warming

pi_harness `octavius-warm.ts`, RPC prompt `/warm`. `stt_start`, a `typing_start` WS frame (no client sends it yet), `load_conversation`, `doc_chat_open` (these four start the process if needed), `restore_session`, `doc_chat_model` and `chat_model` warm the conversation's process. Startup and recovery (after a failed warm or turn, retried with backoff until one succeeds) warm system + tools through a short-lived `--no-session` process. All fire-and-forget (`PiProcessManager.request_warm`); a process with no turns yet is still seeded. A model only warms once it has a per-model template, i.e. after its first real turn. `/health` → `pi_brain.warm`: counts and last result (`prompt_n` = tokens prefilled, `cache_n` = from cache).

## Failover

Octavius-driven over RPC (`set_model`); pi's own auto-retry is off.

- Hops: `OCTAVIUS_PI_MODEL`, then `OCTAVIUS_PI_FALLBACK_MODELS`. Since 2026-12-29 (code defaults and `~/.config/octavius/env`): `router/uv` (Inkling2-mini) → `lb-gufo/qwen4-35b-a3b` → `wh-vllm/glimmer` (Muse). The last two do not use the model router, so pi answers with it down.
- A turn moves on a provider error (5xx, 401, 400/404, refused connect) or when the model is silent for `OCTAVIUS_PI_FIRST_OUTPUT_TIMEOUT_S` (60, before first output) or `OCTAVIUS_PI_SILENCE_TIMEOUT_S` (30, after; thinking counts, tool runs do not). It resumes in the same pi session with a short note; a tool that already ran is not re-run.
- A context overflow moves that turn alone to a bigger-window hop (`OCTAVIUS_PI_MODEL_CONTEXTS`), never touching the shared hop.
- One shared current hop (`FailoverState`): new processes start on it, live ones `set_model` before their turn, and `OCTAVIUS_PI_FAILOVER_COOLDOWN_S` (300) later the next turn tries the primary again. Each failover logs at WARNING; `/health` → `pi_brain.failover`.
- pi's key for the router is `MODEL_ROUTER_KEY` (pi_harness models.json, provider `router`), from the service drop-in `model-router.conf`. Without it every `router/` model 401s.

## Model menus

- **Agent menu** (since 2026-11-02): `GET /api/chat-models` → `{models:[{id,label}], default, enabled}`; client `chat_model {model}` (unknown → default) → server `chat_model {model, label, models, default, enabled}`. The choice belongs to the **connection**: `_apply_chat_model` re-applies it (`PiProcessManager.prefer`, keyed by conversation id) after reset, load, restore and before every pi turn, and skips Reader chats. A client that sends `chat_model` also gets `answered_by {model, label}` before each pi reply. Menu: `PiBrainSettings.chat_models` (`OCTAVIUS_PI_CHAT_MODELS`, same shape as the Reader menu); first entry `auto` (`model: null`) is the shared failover chain with thinking on (not the Reader menu's thinking-off 12B, because Dave reverted thinking-off on the agent over answer quality). Web `/` UI detail: [frontend.md](frontend.md).
- **Menu ids name the model, not the router tier** (`inkling`, `qwen4`, `muse`, `jade`), because clients remember them and tiers move. Never reuse a retired id (`violet`, `uv`, `xray`, `gemma4-26b`): a remembered one falls back to the default.
- **Reader menu** (`OCTAVIUS_PI_READER_MODELS`): see [reader.md](reader.md). `PiProcessManager.prefer` makes a conversation try its chosen model first (hop index `PREFERRED`); a failure there moves the turn to the shared chain without counting against the shared hop. `set_thinking_level` switches thinking per attempt and restores the process's starting level (read via `get_state`) for shared hops. The model that answered (`state.pi_hop`) is what history records (`pi:<model>`).

## Octavius's own tools for pi (`pi_tools_server.py`)

16 local tools (notes, memory, conversation history, reader, reader look-ups; not `download_file`/`process_pdf`/`check_document_status`) are served to pi as the `octavius` MCP server, dispatched through `tools.call_tool`.

- Listens on its own socket, `127.0.0.1:8032` (`OCTAVIUS_PI_TOOLS_PORT`), never on the FastAPI app (Caddy publishes that). Started in the app lifespan (`app_lifespan.py`) only when the pi brain is on.
- Each pi process gets a random token in `PI_OCTAVIUS_TOOLS_TOKEN` (deliberately not an `OCTAVIUS_*` name, which `child_env` strips). `stream_pi_turn` binds it to the turn's `history_session`/`mcp_manager`/session and unbinds in `finally`, so a call outside a turn is a tool error.

## Knobs

`OCTAVIUS_PI_TOOL_TIMEOUT_S` (120; tripled for the `subagent` tool, since `scholar` alone took 228 s) stops a turn whose tool runs past it, with a spoken apology; it is not counted as the hop's fault, so it does not fail over.

`OCTAVIUS_PI_LAUNCHER`, `OCTAVIUS_PI_BIN` (the user service's PATH lacks `~/.local/bin`), `OCTAVIUS_PI_PATH` (prepended to pi's PATH only: the service's PATH finds `/usr/bin/node` 18, which cannot run pi 1.4.0, so the live env points it at nvm's Node 24 — bump it when nvm's version changes; without it every pi start fails with `enableCompileCache` and every warm reports "pi process exited"), `OCTAVIUS_PI_MODEL`, `OCTAVIUS_PI_TURN_TIMEOUT_S` (600), `OCTAVIUS_PI_CONFIRM_TIMEOUT_S` (55), `OCTAVIUS_PI_WARM` (on), `OCTAVIUS_PI_WARM_DEBOUNCE_S` (5), `OCTAVIUS_PI_WARM_RETRY_S` (60), `OCTAVIUS_PI_TOOLS_PORT` (8032), `OCTAVIUS_PI_IDLE_REAP_S`. `/health` → `pi_brain`.

Tests: `tests/test_pi_brain.py` runs against `tests/fake_pi_rpc.py` (a scripted `pi --mode rpc` subprocess); `tests/test_pi_tools_server.py`; `tests/test_chat_model.py`.

## Reopening a session

`pi_sessions.py`, table `pi_sessions` (conversation → pi session file, last synced message id, starting thinking level), written after every pi turn.

- A new process for that conversation starts with `--session <file>`. Messages recorded after the synced id (native image or file turns, a crash before the row was written) go into the first prompt as text, with the taint marker if the conversation read private data. The guard finds earlier private reads in the session file itself.
- The first reply is a cold prefill, about 22 s for 68k tokens on Inkling (~3,200 tokens/s, 2026-12-31); the client shows "Picking the conversation back up...". `/warm` cannot help: a reopened process has no captured payload, so it warms only the template. The first-output limit grows with the session size (`RESUME_TOKENS_PER_S`), or a big session would be taken for a dead model.
- It starts fresh instead when the file is missing or pi cannot open it. A session that kills pi, or that every model rejects as a bad request, on its first turn is dropped from the table (the file stays). Unreachable models do not drop it.
- Conversations from before 2026-12-31 have no row and use the transcript. A loaded thread that is not a voice conversation gets a new record, so it does too.
- `/health` → `pi_brain.resumes`, `resume_failures`.

## Opening an Octavius session in a terminal

Session files are under `~/.local/state/octavius-pi/sessions/`. To continue one by hand:

```bash
set -a; source ~/.config/model-router.env; set +a
PI_OCTAVIUS_MODEL=router/uv ../pi_harness/scripts/pi-octavius --fork <session id or prefix>
```

`--fork` leaves the original untouched. What is said there never reaches Octavius's history, and the `mcp__octavius__*` tools (notes, memory, reader) are absent, because their token exists only inside the service.
