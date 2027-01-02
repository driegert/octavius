"""pi as Octavius's brain (docs/pi-backend-design.md, rollout step 2).

With ``OCTAVIUS_BRAIN=pi``, voice and text turns run on a long-lived
``pi --mode rpc`` process per conversation (pi_harness ``scripts/pi-octavius``,
the ``octavius`` profile) instead of agent.py's loop. Octavius keeps everything
else: STT, TTS, the WebSocket protocol and the history DB, which stays the
authoritative record. A pi session is a working cache of the model's context:
when a process is missing or died, the next one reopens the conversation's saved pi
session (``pi_sessions.py``); without a usable one it starts fresh, seeded with a compact
transcript of the in-memory ``Conversation`` (itself loaded from SQLite on
restore/attach/load).

``stream_pi_turn`` has ``agent.stream_agent_turn``'s contract (an async
generator of sentences), so ``run_turn`` treats both brains alike. Speaking rule,
phase 1: an assistant message is spoken only once its ``message_end`` says
``stopReason: "stop"``; text that came with tool calls is discarded, exactly as
agent.py does. Image turns, vision threads, item chat and file turns stay native.

Guardrails pi lacks (checked in step 1): pi has no tool-round cap, so this module
counts ``turn_end``, steers at ``PiBrainSettings.steer_round`` and aborts at
``max_rounds``. Confirmations that octavius-guard asks for over RPC
(``extension_ui_request``, vikunja writes) are spoken as a question; Dave's next
transcript or text input answers it (``WebSocketSessionHandler._spawn_turn``).
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import json
import logging
import os
import re
import signal
import time
from datetime import datetime
from pathlib import Path
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

from settings import settings
from tts import breaks_outside_math

log = logging.getLogger(__name__)

STEER_MESSAGE = (
    "[System note: You have used many tool calls. Summarize what you've found so far "
    "and respond to Dave now. Do not make more tool calls for this reply; his next message "
    "starts fresh.]"
)
ROUND_CAP_REPLY = (
    "I ran into a limit on how many tool calls I can make. Could you try rephrasing your request?"
)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
SEED_MESSAGES = 20
SEED_CHARS_PER_MESSAGE = 800
SEED_TOTAL_CHARS = 6000
# A confirmation is a short, clear yes and nothing else: the whole utterance must
# match, and any negation or hedge anywhere cancels ("yes, but wait" is a no).
YES_RE = re.compile(
    r"^\W*(yes|yeah|yep|yup|sure|ok|okay|confirm(ed)?|do it|go ahead|please do|affirmative)"
    r"(\W+(please|do it|go ahead|thanks|thank you))?\W*$",
    re.IGNORECASE,
)
NO_WORDS = re.compile(
    r"\b(no|not|don'?t|do not|wait|cancel|stop|never|hold on|but)\b", re.IGNORECASE,
)
CONFIRM_VALUE_CHARS = 80
STDOUT_LIMIT = 64 * 1024 * 1024  # one JSONL record can carry a whole tool result or image
ABORT_SETTLE_S = 10.0
CLEAR_QUEUE_TIMEOUT_S = 2.0
RESUMING_STATUS = "Picking the conversation back up..."
# A reopened session is a cold prefill: Inkling reads ~3,200 tokens/s at 70k (2026-12-31), and
# slows as the context grows. The first-output budget grows by a second per this many tokens until it has answered once.
RESUME_TOKENS_PER_S = 1500
SAVE_SESSION_TIMEOUT_S = 3.0
COMPACTING_STATUS = "Tidying up the conversation..."
COMMAND_TIMEOUT_S = 30.0
# /warm (pi_harness extensions/octavius-warm.ts) reports through this status key.
WARM_STATUS_KEY = "octavius-warm"
WARM_COMMAND_TIMEOUT_S = 30.0  # covers pi start-up when the warm is a process's first command
WARM_RESULT_TIMEOUT_S = 90.0  # the extension's own fetch timeout is 60 s
SET_MODEL_TIMEOUT_S = 10.0
# Sent as the next prompt when a hop fails mid-turn. pi's session already holds Dave's
# message (and any tool results), and RPC has no "continue", so a short user message
# stands in for it. The failed assistant message is dropped from the model's context by pi.
RESUME_MESSAGE = (
    "[System note: the previous attempt to answer was cut off by a connection problem. "
    "Answer Dave's last message now.]"
)
SPOKEN_RESUME_TEMPLATE = (
    "[System note: the previous attempt to answer was cut off by a connection problem. "
    "You have already said this aloud to Dave: {spoken!r}. Continue from there without "
    "repeating it; if nothing more is needed, say a brief closing sentence.]"
)
TOOL_TIMEOUT_REPLY = "Sorry, that is taking too long and I had to stop it. Please try again."
SUBAGENT_TOOL_BUDGET_FACTOR = 3  # scholar alone took 228 s in the step-1 run
CONTEXT_OVERFLOW_REPLY = (
    "This conversation has grown too long for the model I can reach right now. "
    "Please start a new conversation."
)
RESUME_AFTER_TOOLS_MESSAGE = (
    "[System note: the previous attempt to answer was cut off by a connection problem after "
    "your tool calls. Their results are above; do not repeat them. Answer Dave's last message now.]"
)


class PiTurnError(RuntimeError):
    """A pi turn failed: process died, prompt rejected, provider error or timeout."""


class ToolTimeout(PiTurnError):
    """A tool ran past ``tool_timeout_s``; the turn is stopped. Not the model hop's fault."""


class HopFailure(PiTurnError):
    """The model hop serving a turn failed; the turn may move to the next hop.

    ``kind`` uses service_clients.classify_chain_error's names: auth, client_error,
    server_error, connect, timeout, bad_response.
    """

    def __init__(self, kind: str, reason: str):
        super().__init__(f"{kind}: {reason}")
        self.kind = kind
        self.reason = reason


_STATUS_RE = re.compile(r"^\s*(\d{3})\b")
_CONNECT_RE = re.compile(
    r"connection|connect |econnrefused|econnreset|enotfound|ehostunreach|getaddrinfo|fetch failed|"
    r"socket|network|other side closed|terminated|stream (?:was )?(?:interrupted|ended)",
    re.IGNORECASE,
)
# vLLM: "maximum context length is N tokens"; llama.cpp: "request exceeds the available context
# size" (exceed_context_size_error); others: "prompt is too long", "too many tokens".
_OVERFLOW_RE = re.compile(
    r"context.?(?:length|size|window)|exceed\w* .{0,40}context|too many (?:input )?tokens|"
    r"prompt is too long|input is too long|maximum .{0,20}tokens",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(r"timed? ?out|timeout|etimedout", re.IGNORECASE)


def classify_provider_error(message: str) -> str:
    """Bucket a pi provider errorMessage the way service_clients.classify_chain_error does.

    pi writes HTTP failures as ``"<status>: <body>"`` and transport failures as the
    SDK's text (``"Connection error."``, ``"Request timed out."``).
    """
    text = message or ""
    if _OVERFLOW_RE.search(text):
        return "context_overflow"  # about this request, not the hop: never trips the breaker
    m = _STATUS_RE.match(text)
    if m:
        status = int(m.group(1))
        if status in (401, 403):
            return "auth"
        if status == 408:
            return "timeout"
        if status >= 500 or status == 429:
            return "server_error"
        if status >= 400:
            return "client_error"  # 400/404: usually the alias is missing from that endpoint
    if _TIMEOUT_RE.search(text):
        return "timeout"
    if _CONNECT_RE.search(text):
        return "connect"
    return "bad_response"


# Events that prove the model is generating (they reset the silence watchdog).
PROGRESS_EVENTS = frozenset({"message_start", "message_update", "message_end", "turn_start", "turn_end"})


PREFERRED = -1  # hop index of a conversation's chosen model (not in the shared chain)


def _larger_context_hop(manager: "PiProcessManager", failed: int, tried: set) -> int | None:
    """The first untried hop whose configured window is bigger than the failed hop's."""
    contexts = getattr(manager.cfg, "model_contexts", None) or {}
    hops = manager.failover.hops
    have = contexts.get(hops[failed])
    if not have:
        return None
    for i, hop in enumerate(hops):
        if i not in tried and (contexts.get(hop) or 0) > have:
            return i
    return None


async def _abort(proc: "PiRpcProcess") -> None:
    """Abort pi's run. The queue goes first: after an abort pi carries on with queued steers."""
    try:
        await proc.command("clear_queue", timeout=CLEAR_QUEUE_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.warning("pi: clear_queue timed out; aborting anyway")
    await proc.command("abort", timeout=ABORT_SETTLE_S)


async def _send_prompt(proc: "PiRpcProcess", message: str, compaction_s: float, on_compaction) -> dict:
    """Send a prompt and wait for pi's acknowledgement.

    pi compacts an over-full session before it acknowledges, so time spent compacting does
    not count against COMMAND_TIMEOUT_S; it has its own limit, ``compaction_s``.
    """
    task = asyncio.create_task(proc.command("prompt", timeout=COMMAND_TIMEOUT_S + compaction_s, message=message))
    try:
        waited = 0.0
        announced = False
        last = time.monotonic()
        while True:
            done, _ = await asyncio.wait({task}, timeout=0.2)
            if done:
                return task.result()
            now = time.monotonic()
            if proc.compacting:
                if not announced:
                    announced = True
                    await on_compaction()
            else:
                waited += now - last
            last = now
            if waited > COMMAND_TIMEOUT_S:
                raise asyncio.TimeoutError
    finally:
        if not task.done():
            task.cancel()


async def _stop_run(proc: "PiRpcProcess", events: asyncio.Queue, on_event=None) -> bool:
    """Abort pi's current run and wait for it to settle. False: pi is stuck or gone.

    ``on_event`` sees every event drained on the way (a tool may still finish, a dialog
    may be pending), so the turn's bookkeeping stays true.
    """
    try:
        await _abort(proc)
        while True:
            ev = await asyncio.wait_for(events.get(), ABORT_SETTLE_S)
            if on_event is not None:
                await on_event(ev)
            if ev.get("type") == "agent_settled":
                return True
            if ev.get("type") == "_exit":
                return False
    except Exception:
        return False


def is_yes(text: str) -> bool:
    text = text or ""
    return bool(YES_RE.match(text)) and not NO_WORDS.search(text)


def tool_label(pi_tool_name: str) -> str:
    """Status label for a pi tool name, reusing Octavius's labels.

    pi names MCP tools ``mcp__<server>__<tool>``; Octavius's labels key the
    prefixed form ``<server>_<tool>`` (``email_hybrid_search``).
    """
    if pi_tool_name == "subagent":
        return "Researching"
    if not pi_tool_name.startswith("mcp__"):
        return settings.tool_labels.get(pi_tool_name, pi_tool_name)
    _, server, tool = pi_tool_name.split("__", 2)
    # Prefixed servers (email) are labelled by `<server>_<tool>`, others by bare tool name.
    return settings.tool_labels.get(f"{server}_{tool}") or settings.tool_labels.get(tool, tool)


_SENTENCE_GAP = re.compile(r"(?<=[.!?])\s+")


def split_sentences(text: str) -> list[str]:
    """Sentences for the voice, each carrying the break that followed it.

    The reply is these joined back together, so a line break after a full stop
    (between list items or paragraphs) must survive; anything else is one space.
    An equation is never split, whatever punctuation it holds.
    """
    text = text.strip()
    out = []
    start = 0
    for match in breaks_outside_math(_SENTENCE_GAP, text):
        sentence = text[start:match.start()].strip()
        gap = match.group()
        start = match.end()
        if sentence:
            out.append(sentence + ("\n" * min(gap.count("\n"), 2) if "\n" in gap else " "))
    if text[start:].strip():
        out.append(text[start:].strip())
    return out


def message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(
        b.get("text", "") for b in content or []
        if isinstance(b, dict) and b.get("type") == "text"
    )


# The guard (pi_harness octavius-guard.ts) only sees the tool results in a pi session, so a
# replayed transcript of a conversation that read private data would start untainted. A
# seed carrying this marker taints the new session instead. Keep in step with the guard.
TAINT_MARKER = "[[octavius:private-context]]"
# Octavius's own tools that return Dave's notes, history or memory (the guard's
# PRIVATE_OCTAVIUS_TOOLS), and the native brain's private MCP servers.
PRIVATE_LOCAL_TOOLS = frozenset({
    "read_note", "edit_note", "commit_edit", "search_conversation_history",
    "read_conversation", "what_do_you_know", "correct", "forget", "consult_specialist",
})
NATIVE_PRIVATE_SERVERS = frozenset({"evangeline-email", "vault-search", "vikunja-tasks"})


def _private_pi_servers(launcher: str) -> frozenset[str] | None:
    """pi_harness's privateServers (private-data.json beside the launcher's repo); None if unreadable."""
    try:
        path = Path(launcher).resolve().parent.parent / "private-data.json"
        servers = json.loads(path.read_text()).get("privateServers")
        return frozenset(s for s in servers if isinstance(s, str)) if isinstance(servers, list) else None
    except Exception:
        return None


def conversation_read_private(conn, conv_id: int, launcher: str) -> bool:
    """Whether any recorded tool call in this conversation returned private data.

    Fails closed: with the guard's config unreadable, any MCP tool but the public
    Octavius tools counts.
    """
    rows = conn.execute(
        "SELECT DISTINCT t.tool_name, t.server_name FROM tool_calls t "
        "JOIN messages m ON m.id = t.message_id WHERE m.conversation_id = ?",
        (conv_id,),
    ).fetchall()
    private_servers = _private_pi_servers(launcher)
    for name, server in rows:
        if server in NATIVE_PRIVATE_SERVERS or name in PRIVATE_LOCAL_TOOLS:
            return True
        if name.startswith("mcp__"):
            pi_server, _, tool = name[len("mcp__"):].partition("__")
            if pi_server == "octavius":
                if tool in PRIVATE_LOCAL_TOOLS:
                    return True
            elif private_servers is None or pi_server in private_servers:
                return True
    return False


def build_seed(messages: list[dict], private: bool = False,
               title: str = "Earlier in this conversation, restored from history") -> str:
    """Compact transcript of earlier user/assistant turns for a fresh pi session.

    ``private``: the conversation read private data earlier, so the seed carries
    TAINT_MARKER and the guard treats the new session as tainted.
    """
    lines: list[str] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            continue
        text = content.strip()
        if len(text) > SEED_CHARS_PER_MESSAGE:
            text = text[:SEED_CHARS_PER_MESSAGE] + "…"
        lines.append(f"{'Dave' if role == 'user' else 'Octavius'}: {text}")
    lines = lines[-SEED_MESSAGES:]
    while lines and sum(len(line) + 1 for line in lines) > SEED_TOTAL_CHARS:
        lines.pop(0)
    if not lines:
        return ""
    return (
        (f"{TAINT_MARKER} This conversation read Dave's private data earlier.\n" if private else "")
        + f"[{title}]\n"
        + "\n".join(lines)
        + "\n[End of earlier conversation]"
    )


def build_prompt(text: str, style: str, memory: str = "", seed: str = "", context: str = "") -> str:
    """The RPC prompt for one turn: per-turn context rides in the user message,
    never in the system prompt, so the cached prefix stays identical."""
    blocks = [style]
    if context:
        blocks.append(context)
    if memory:
        blocks.append(memory)
    if seed:
        blocks.append(seed)
    if len(blocks) > 1:
        blocks.append("Dave's message:\n" + text)
    else:
        blocks.append(text)
    return "\n\n".join(blocks)


def now_line(now: datetime | None = None) -> str:
    """The current local time, for the turn's message: pi's system prompt has only the date,
    and a time there would change the cached prefix every turn."""
    return f"[Now: {(now or datetime.now()).strftime('%A, %B %d, %Y, %I:%M %p')}]"


def child_env(cfg, model: str | None = None) -> dict[str, str]:
    """pi's environment: Octavius's own config and keys (OCTAVIUS_*) stay out.

    ``model`` is the failover hop a new process starts on (default: the primary).
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("OCTAVIUS_")}
    env["PI_BIN"] = cfg.pi_bin
    env["PI_OCTAVIUS_MODEL"] = model or cfg.model
    prepend = getattr(cfg, "path_prepend", "")
    if prepend:
        env["PATH"] = prepend + os.pathsep + env.get("PATH", "")
    return env


class PiRpcProcess:
    """One ``pi --mode rpc`` child: JSONL commands in, responses and events out."""

    _ids = itertools.count(1)

    def __init__(self, argv: list[str], env: dict[str, str] | None = None):
        self.argv = argv
        self.env = env
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()  # one driver at a time
        self.last_used = time.monotonic()
        self.turns = 0
        self._pending: dict[str, asyncio.Future] = {}
        self._events: asyncio.Queue | None = None
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=20)
        self._tasks: list[asyncio.Task] = []
        # Called with each octavius-warm report (a dict); set by PiProcessManager.
        self.on_warm = None
        # This process's credential for the loopback tools server (pi_tools_server);
        # revoked when the process is killed.
        self.tool_token: str | None = None
        self.on_kill = None
        # The provider/model id this process's session is on (failover hop).
        self.model: str | None = None
        # pi thinking level now set, and the one the process started with (read on first change).
        self.thinking: str | None = None
        self.default_thinking: str | None = None
        self.session_file: str | None = None
        # Set when the process reopened a saved session: its last synced message id and size.
        self.resumed_from: int | None = None
        self.resumed_tokens = 0
        # pi is summarizing the session (compaction_start seen, no compaction_end yet).
        self.compacting = False

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.env,
            # Its own process group, so pi and its MCP/subagent children die together.
            start_new_session=True,
            limit=STDOUT_LIMIT,
        )
        self._tasks = [
            asyncio.create_task(self._read_stdout()),
            asyncio.create_task(self._read_stderr()),
        ]

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                # StreamReader.readline splits on LF only, as the RPC framing requires
                # (U+2028/U+2029 inside JSON strings are not record boundaries).
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    record = json.loads(line.decode("utf-8").rstrip("\r\n"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if record.get("type") == "response" and record.get("id") in self._pending:
                    fut = self._pending.pop(record["id"])
                    if not fut.done():
                        fut.set_result(record)
                    continue
                if (
                    record.get("type") == "extension_ui_request"
                    and record.get("method") == "setStatus"
                    and record.get("statusKey") == WARM_STATUS_KEY
                ):
                    self._warm_report(record.get("statusText"))
                    continue
                if record.get("type") in ("compaction_start", "compaction_end"):
                    self._note_compaction(record)
                if self._events is not None:
                    self._events.put_nowait(record)
                elif record.get("type") == "extension_ui_request" and record.get("method") in (
                    "select", "confirm", "input", "editor"
                ):
                    # Nobody is driving a turn: dismiss, never leave pi blocked.
                    await self.respond_ui(record.get("id"), cancelled=True)
        except Exception:
            log.exception("pi stdout reader failed")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(PiTurnError("pi process exited"))
            self._pending.clear()
            if self._events is not None:
                self._events.put_nowait({"type": "_exit"})

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self._stderr_tail.append(line.decode("utf-8", "replace").rstrip()[:300])

    def _note_compaction(self, record: dict) -> None:
        self.compacting = record.get("type") == "compaction_start"
        if self.compacting:
            log.info("pi: compacting the session (%s)", record.get("reason"))
        elif record.get("errorMessage"):
            log.warning("pi: %s", str(record["errorMessage"])[:200])
        else:
            result = record.get("result") or {}
            log.info("pi: compaction %s, %s -> %s tokens", "aborted" if record.get("aborted") else "done",
                     result.get("tokensBefore"), result.get("estimatedTokensAfter"))

    def _warm_report(self, text) -> None:
        try:
            report = json.loads(text) if isinstance(text, str) else None
            if isinstance(report, dict) and self.on_warm is not None:
                self.on_warm(report)
        except Exception:
            log.debug("Unreadable warm report", exc_info=True)

    async def warm(self) -> str:
        """Send ``/warm``. Returns the prompt disposition; the warm itself runs in pi.

        "handled" is the only good answer: anything else means the octavius-warm
        extension is not loaded and pi took "/warm" as a message to the model, so
        that run is aborted at once.
        """
        resp = await self.command("prompt", timeout=WARM_COMMAND_TIMEOUT_S, message="/warm")
        if not resp.get("success"):
            raise PiTurnError(f"pi rejected /warm: {resp.get('error')}")
        disposition = (resp.get("data") or {}).get("disposition") or "?"
        if disposition != "handled":
            try:
                await self.command("abort", timeout=ABORT_SETTLE_S)
            except Exception:
                log.warning("pi: aborting an unhandled /warm failed", exc_info=True)
        return disposition

    async def use_model(self, model: str) -> None:
        """Switch the session to ``model`` (``provider/id``) if it is not on it already.

        Raises HopFailure when pi does not know the model (a missing alias).
        """
        if self.model == model:
            return
        provider, _, model_id = model.partition("/")
        resp = await self.command("set_model", timeout=SET_MODEL_TIMEOUT_S, provider=provider, modelId=model_id)
        if not resp.get("success"):
            raise HopFailure("client_error", f"set_model {model}: {resp.get('error')}")
        self.model = model

    async def use_thinking(self, level: str | None) -> None:
        """Set pi's thinking level; None restores the level the process started with."""
        if self.default_thinking is None:
            resp = await self.command("get_state", timeout=COMMAND_TIMEOUT_S)
            self.default_thinking = (resp.get("data") or {}).get("thinkingLevel") or "medium"
            self.thinking = self.thinking or self.default_thinking
        target = level or self.default_thinking
        if self.thinking == target:
            return
        resp = await self.command("set_thinking_level", timeout=COMMAND_TIMEOUT_S, level=target)
        if not resp.get("success"):
            raise HopFailure("client_error", f"set_thinking_level {target}: {resp.get('error')}")
        self.thinking = target

    def stderr_tail(self) -> str:
        return " | ".join(self._stderr_tail)

    async def _write(self, record: dict) -> None:
        if not self.alive or self.proc.stdin is None:
            raise PiTurnError("pi process is not running")
        self.proc.stdin.write((json.dumps(record) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def command(self, type_: str, timeout: float = COMMAND_TIMEOUT_S, **fields) -> dict:
        rid = f"oc-{next(self._ids)}"
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._write({"id": rid, "type": type_, **fields})
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def respond_ui(self, rid: str | None, **fields) -> None:
        if rid is None:
            return
        try:
            await self._write({"type": "extension_ui_response", "id": rid, **fields})
        except PiTurnError:
            pass

    def subscribe(self) -> asyncio.Queue:
        self._events = asyncio.Queue()
        return self._events

    def unsubscribe(self) -> None:
        self._events = None

    async def kill(self) -> None:
        if self.on_kill is not None:
            self.on_kill(self)
        for task in self._tasks:
            task.cancel()
        if self.proc is None or self.proc.returncode is not None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(self.proc.wait(), 3)
        except asyncio.TimeoutError:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await self.proc.wait()


@dataclass
class FailoverState:
    """The shared "current hop": a circuit breaker over the model chain.

    Every conversation's pi process serves the same models, so one failure is
    everyone's news. ``index`` is the hop new turns start on; it moves down the
    chain on a failure and snaps back to the primary after ``cooldown_s`` (the
    next turn simply tries it, and a primary that is still down moves it on again).
    """

    hops: tuple
    cooldown_s: float
    index: int = 0
    since: float = 0.0  # monotonic time of the last move off the primary
    failovers: int = 0
    returns: int = 0
    # Bumped on every move of the shared hop (cooldown return included). An attempt carries the
    # generation it started under: a failure from an older one is news about a hop the shared
    # state has already moved past, and must not move everyone off the primary again.
    generation: int = 0
    stale_failures: int = 0
    local: dict = field(default_factory=dict)  # turn-local problems (context_overflow, empty_output)
    by_kind: dict = field(default_factory=dict)
    last_failure: dict | None = None

    def current(self) -> int:
        if self.index > 0 and time.monotonic() - self.since >= self.cooldown_s:
            log.info("pi failover: cooldown over, trying %s again", self.hops[0])
            self.index = 0
            self.returns += 1
            self.generation += 1
        return self.index

    @property
    def context_overflows(self) -> int:
        return self.local.get("context_overflow", 0)

    def note_local(self, index: int, kind: str, reason: str) -> None:
        """A problem with one request (too big, empty answer), not the hop: counted only."""
        self.local[kind] = self.local.get(kind, 0) + 1
        self.last_failure = {
            "hop": self.hops[index], "kind": kind, "reason": reason[:200], "at": time.time(),
        }

    def model(self) -> str:
        return self.hops[self.current()]

    def fail(self, index: int, kind: str, reason: str, generation: int | None = None) -> int | None:
        """Hop ``index`` failed: note it, and return the hop to try next (None: chain exhausted).

        ``generation`` is the one the failing attempt started under; a stale one is recorded
        but leaves the shared hop alone.
        """
        self.by_kind[kind] = self.by_kind.get(kind, 0) + 1
        self.last_failure = {
            "hop": self.hops[index], "kind": kind, "reason": reason[:200], "at": time.time(),
        }
        if generation is not None and generation != self.generation:
            self.stale_failures += 1
            log.warning("pi failover: %s failed (%s: %s) after the shared hop moved on; not moving it",
                        self.hops[index], kind, reason[:200])
            return index + 1 if index + 1 < len(self.hops) else None
        # Another conversation may already have moved the shared hop past this one.
        nxt = max(index + 1, self.index)
        if nxt >= len(self.hops):
            log.error("pi failover: %s failed (%s: %s); no hops left", self.hops[index], kind, reason[:200])
            # All hops down: start the next turn from the top, not on the smallest hop.
            if self.index != 0:
                self.index = 0
                self.generation += 1
            return None
        if nxt > self.index:
            self.index = nxt
            self.since = time.monotonic()
            self.failovers += 1
            self.generation += 1
        log.warning("pi failover: %s failed (%s: %s); moving to %s",
                    self.hops[index], kind, reason[:200], self.hops[nxt])
        return nxt

    def health(self) -> dict:
        # Read-only: a /health poll must not trigger the return to the primary.
        remaining = max(0.0, self.cooldown_s - (time.monotonic() - self.since)) if self.index > 0 else 0.0
        return {
            "current": self.hops[self.index],
            "hops": list(self.hops),
            "failed_over": self.index > 0,
            "cooldown_remaining": round(remaining, 1),
            "failovers": self.failovers,
            "stale_failures": self.stale_failures,
            "context_overflows": self.context_overflows,
            "turn_local": dict(self.local),
            "returns_to_primary": self.returns,
            "failures_by_kind": dict(self.by_kind),
            "last_failure": self.last_failure,
        }


@dataclass
class PiProcessManager:
    """conversation_id → pi process. Lazy start, idle reaping, killed on shutdown."""

    cfg: object
    processes: dict[int, PiRpcProcess] = field(default_factory=dict)
    starts: int = 0
    failures: int = 0
    last_error: str | None = None
    _reaper: asyncio.Task | None = None
    warm_stats: "WarmStats" = field(default_factory=lambda: WarmStats())
    _start_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _warm_tasks: set = field(default_factory=set)
    _last_warm_request: dict = field(default_factory=dict)
    _recovery: asyncio.Task | None = None
    # pi_tools_server.PiToolsServer when running (main.py's lifespan sets it).
    tools_server: object = None
    failover: FailoverState = field(init=False)
    # conversation id → (model, thinking level or None): a Reader chat's or agent menu's chosen model, tried
    # before the shared chain (stream_pi_turn) and warmed instead of the current hop.
    preferred: dict = field(default_factory=dict)
    # pi_sessions.PiSessionStore: where to find a conversation's pi session after a restart.
    sessions: object = None
    resumes: int = 0
    resume_failures: int = 0

    def __post_init__(self):
        self.failover = FailoverState(
            hops=(self.cfg.model, *getattr(self.cfg, "fallback_models", ())),
            cooldown_s=getattr(self.cfg, "failover_cooldown_s", 300.0),
        )

    def argv(self) -> list[str]:
        return [self.cfg.launcher, "--mode", "rpc"]

    async def get(self, conv_id: int) -> tuple[PiRpcProcess, bool]:
        """The live process for a conversation, and whether it was just started."""
        # One start at a time: a warm trigger and a turn may ask for the same
        # conversation's process together, and must not start two.
        async with self._start_lock:
            proc = self.processes.get(conv_id)
            if proc is not None and proc.alive:
                return proc, False
            if proc is not None:
                await proc.kill()
            proc = await self._resume(conv_id)
            if proc is None:
                proc = self._new_process()
                await proc.start()
                await self._configure(proc)
            self.processes[conv_id] = proc
            self.starts += 1
            log.info("pi: started process %s for conversation %s", proc.proc.pid, conv_id)
            return proc, True

    async def _resume(self, conv_id: int) -> PiRpcProcess | None:
        """A process on the conversation's saved pi session; None: start a fresh one."""
        if self.sessions is None:
            return None
        proc = None
        try:
            saved = await asyncio.to_thread(self.sessions.load, conv_id)
            if saved is None:
                return None
            proc = self._new_process(["--session", saved.session_file])
            await proc.start()
            await self._configure(proc)
            state = (await proc.command("get_state")).get("data") or {}
            if state.get("sessionFile") != saved.session_file or not state.get("messageCount"):
                raise PiTurnError("pi did not open the saved session")
            stats = (await proc.command("get_session_stats")).get("data") or {}
            proc.session_file = saved.session_file
            proc.resumed_from = saved.synced_message_id
            proc.resumed_tokens = int((stats.get("contextUsage") or {}).get("tokens") or 0)
            # pi restores the session's last thinking level, which a model menu may have set.
            proc.thinking = state.get("thinkingLevel")
            proc.default_thinking = saved.thinking or proc.thinking
            self.resumes += 1
            log.info("pi: reopened the session of conversation %s (%d messages, %d tokens)",
                     conv_id, state["messageCount"], proc.resumed_tokens)
            return proc
        except Exception as exc:
            self.resume_failures += 1
            log.warning("pi: could not reopen the session of conversation %s (%s); starting fresh", conv_id, exc)
            if proc is not None:
                await proc.kill()
            return None
        except asyncio.CancelledError:
            if proc is not None:
                await proc.kill()
            raise

    async def save_session(self, conv_id: int) -> None:
        """Note that pi's session file is in step with the history DB. Never raises."""
        proc = self.processes.get(conv_id)
        if self.sessions is None or proc is None or not proc.alive or proc.turns == 0:
            return
        try:
            if proc.session_file is None or proc.default_thinking is None:
                state = (await proc.command("get_state", timeout=SAVE_SESSION_TIMEOUT_S)).get("data") or {}
                proc.session_file = state.get("sessionFile")
                if proc.default_thinking is None:  # no menu has changed it, so this is the start level
                    proc.default_thinking = proc.thinking = state.get("thinkingLevel")
            if proc.session_file:
                await asyncio.to_thread(self.sessions.save, conv_id, proc.session_file, proc.default_thinking)
        except Exception:
            log.warning("pi: could not save the session of conversation %s", conv_id, exc_info=True)

    async def abandon_session(self, conv_id: int, why: str) -> None:
        """The session itself is the problem: the next turn starts fresh from a transcript."""
        log.warning("pi: giving up the session of conversation %s (%s)", conv_id, why)
        await self.discard(conv_id)
        if self.sessions is not None:
            try:
                await asyncio.to_thread(self.sessions.forget, conv_id)
            except Exception:
                log.warning("pi: could not forget the session of conversation %s", conv_id, exc_info=True)

    def _new_process(self, extra: list[str] | None = None) -> PiRpcProcess:
        argv = self.argv()
        if extra:
            argv = argv[:1] + extra + argv[1:]
        # A process started while failed over starts on the current hop.
        hop = self.failover.model()
        env = child_env(self.cfg, hop)
        proc = PiRpcProcess(argv, env)
        proc.model = hop
        if self.tools_server is not None:
            # Every process, warm-only ones included, needs a token to list the
            # octavius tools: the tool list must match across processes for the cache.
            proc.tool_token = env["PI_OCTAVIUS_TOOLS_TOKEN"] = self.tools_server.new_token()
            # The real bound port, so a changed OCTAVIUS_PI_TOOLS_PORT cannot desync pi's catalog.
            env["PI_OCTAVIUS_TOOLS_URL"] = self.tools_server.url
            proc.on_kill = lambda p: self.tools_server.revoke(p.tool_token)
        proc.on_warm = self._on_warm_report
        return proc

    async def _configure(self, proc: PiRpcProcess) -> None:
        """Turn off pi's own retry: it backs off 2+4+8 s on a 5xx before surfacing the
        error, which is time Octavius would rather spend on the next hop."""
        try:
            await proc.command("set_auto_retry", timeout=COMMAND_TIMEOUT_S, enabled=False)
        except Exception as exc:
            log.warning("pi: could not disable auto-retry (%s); failover will be slower", exc)

    def bind_tools(self, proc: PiRpcProcess, session):
        """Bind ``proc``'s tools token to this turn's context; returns the unbind callable."""
        if self.tools_server is None or proc.tool_token is None:
            return lambda: None
        from pi_tools_server import ToolContext
        state = session.state
        return self.tools_server.bind(proc.tool_token, ToolContext(
            history_session=state.history_session,
            mcp_manager=state.mcp_manager,
            session=session,
        ))

    # --- /warm (docs/pi-backend-design.md, "Cache warming") -------------------------
    #
    # Every entry point is fire-and-forget: it schedules a task and returns, the task
    # swallows every error, and nothing on a turn's path ever awaits a warm. The one
    # place a turn can wait on a warm is inside pi (octavius-warm makes the real
    # request wait for an in-flight warm, capped at 20 s), by design.

    def request_warm(self, conv_id: int | None, *, start: bool = False, reason: str = "") -> None:
        """Warm a conversation's process. ``start``: start it first if it has none.

        A conversation with no live process and ``start=False`` is left alone.
        Debounced per conversation (``warm_debounce_s``).
        """
        if not self.cfg.warm or conv_id is None:
            return
        now = time.monotonic()
        last = self._last_warm_request.get(conv_id)
        if last is not None and now - last < self.cfg.warm_debounce_s:
            self.warm_stats.debounced += 1
            return
        self._last_warm_request[conv_id] = now
        self.warm_stats.requested += 1
        self._spawn(self._warm_conversation(conv_id, start, reason))

    def warm_static_prefix(self, reason: str = "startup") -> None:
        """Warm system prompt + tools when no conversation is live (startup, recovery)."""
        if not self.cfg.warm:
            return
        self.warm_stats.requested += 1
        self._spawn(self._warm_any(reason))

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._warm_tasks.add(task)
        task.add_done_callback(self._warm_tasks.discard)

    async def _warm_conversation(self, conv_id: int, start: bool, reason: str) -> None:
        try:
            proc = self.processes.get(conv_id)
            if proc is None or not proc.alive:
                if not start:
                    self.warm_stats.skipped += 1
                    return
                proc, _ = await self.get(conv_id)
            await self._send_warm(proc, reason, conv_id=conv_id)
        except Exception as exc:
            self.warm_stats.note_error(f"{reason}: {exc}")
            log.warning("pi warm (%s) failed: %s", reason, exc)

    async def _warm_any(self, reason: str) -> bool:
        """Warm through a live idle process if there is one, else a short-lived one.

        A short-lived process has no session payload, so it replays the template
        (system + tools). Returns whether the warm reported ``ok``.
        """
        try:
            live = [p for p in self.processes.values() if p.alive and not p.lock.locked()]
            if live:
                proc = max(live, key=lambda p: p.last_used)
                return await self._send_warm(proc, reason, wait=True) == "ok"
            proc = self._new_process(["--no-session"])
            await proc.start()
            try:
                return await self._send_warm(proc, reason, wait=True) == "ok"
            finally:
                await proc.kill()
        except Exception as exc:
            self.warm_stats.note_error(f"{reason}: {exc}")
            log.warning("pi warm (%s) failed: %s", reason, exc)
            return False

    async def _send_warm(self, proc: PiRpcProcess, reason: str, wait: bool = False,
                         conv_id: int | None = None) -> str | None:
        if proc.lock.locked():
            # A turn is running: its own request is warming the slot.
            self.warm_stats.skipped += 1
            return None
        # Warm the model the next turn will use: after a failover (or the return to the
        # primary) an idle process may still be on another hop.
        model, thinking = self.preferred.get(conv_id) or (self.failover.model(), None)
        try:
            await proc.use_model(model)
            await proc.use_thinking(thinking)
        except Exception as exc:
            log.warning("pi: could not switch to %s before warming: %s", model, exc)
        fut: asyncio.Future | None = None
        if wait:
            fut = asyncio.get_running_loop().create_future()
            proc.on_warm = lambda r: (self._on_warm_report(r), r.get("event") == "warm"
                                      and not fut.done() and fut.set_result(r))
        try:
            disposition = await proc.warm()
            self.warm_stats.sent += 1
            if disposition != "handled":
                self.warm_stats.unsupported += 1
                self.warm_stats.note_error(f"/warm not handled by pi ({disposition}); is octavius-warm loaded?")
                return None
            log.info("pi: /warm sent (%s)", reason)
            if fut is None:
                return None
            report = await asyncio.wait_for(fut, WARM_RESULT_TIMEOUT_S)
            return report.get("result")
        finally:
            proc.on_warm = self._on_warm_report

    def _on_warm_report(self, report: dict) -> None:
        self.warm_stats.record(report)
        if report.get("event") == "warm":
            log.info(
                "pi warm %s (%s): prompt_n=%s cache_n=%s prefill=%sms wall=%sms%s",
                report.get("result"), report.get("source", "-"), report.get("prompt_n"),
                report.get("cache_n"), report.get("prefill_ms"), report.get("wall_ms"),
                f" ({report['reason']})" if report.get("reason") else "",
            )
            if report.get("result") in ("error", "timeout"):
                self.schedule_recovery()
        elif report.get("event") == "wait":
            log.info("pi: real request waited %sms for a warm%s",
                     report.get("waited_ms"), " (capped)" if report.get("capped") else "")

    def schedule_recovery(self) -> None:
        """After a failed warm or turn, warm every ``warm_retry_s`` until one succeeds.

        A dead or reloading model server is what fails a warm, so the first
        success is the "back up" moment the design's recovery trigger wants.
        """
        if not self.cfg.warm or (self._recovery is not None and not self._recovery.done()):
            return

        async def loop():
            delay = self.cfg.warm_retry_s
            while True:
                await asyncio.sleep(delay)
                # Back off to 15 min: each retry with no live process starts a pi.
                delay = min(delay * 2, max(self.cfg.warm_retry_s, 900.0))
                self.warm_stats.recovery_attempts += 1
                if await self._warm_any("recovery"):
                    log.info("pi: warm succeeded again (recovery)")
                    return
        self._recovery = asyncio.create_task(loop())

    def prefer(self, conv_id: int, model: str | None, thinking: str | None = None) -> None:
        """Have ``conv_id``'s turns try ``model`` first (None: the shared chain only)."""
        if model:
            self.preferred[conv_id] = (model, thinking)
        else:
            self.preferred.pop(conv_id, None)

    def rekey(self, old: int, new: int) -> None:
        if old in self.preferred:
            self.preferred[new] = self.preferred.pop(old)
        if old == new or old not in self.processes:
            return
        proc = self.processes.pop(old)
        stale = self.processes.pop(new, None)
        self.processes[new] = proc
        if stale is not None and stale is not proc:
            asyncio.create_task(stale.kill())

    async def discard(self, conv_id: int | None) -> None:
        self.preferred.pop(conv_id, None)
        proc = self.processes.pop(conv_id, None) if conv_id is not None else None
        if proc is not None:
            await proc.kill()

    def record_failure(self, err: str) -> None:
        self.failures += 1
        self.last_error = err[:300]

    def start_reaper(self, interval: float = 300.0) -> None:
        async def loop():
            while True:
                await asyncio.sleep(interval)
                await self.reap_idle()
        self._reaper = asyncio.create_task(loop())

    async def reap_idle(self) -> None:
        now = time.monotonic()
        for conv_id, proc in list(self.processes.items()):
            if not proc.alive or (not proc.lock.locked() and now - proc.last_used > self.cfg.idle_reap_s):
                log.info("pi: reaping process for conversation %s", conv_id)
                await self.discard(conv_id)

    async def shutdown(self) -> None:
        if self._reaper:
            self._reaper.cancel()
        if self._recovery:
            self._recovery.cancel()
        for task in list(self._warm_tasks):
            task.cancel()
        for conv_id in list(self.processes):
            await self.discard(conv_id)

    def health(self) -> dict:
        return {
            "brain": self.cfg.brain,
            "model": self.cfg.model,
            "failover": self.failover.health(),
            "processes": sum(1 for p in self.processes.values() if p.alive),
            "starts": self.starts,
            "resumes": self.resumes,
            "resume_failures": self.resume_failures,
            "failures": self.failures,
            "last_error": self.last_error,
            "warm": self.warm_stats.health() if self.cfg.warm else {"enabled": False},
        }


@dataclass
class WarmStats:
    """Counters for /health. ``results`` counts the extension's reports by outcome."""

    requested: int = 0
    debounced: int = 0
    sent: int = 0
    skipped: int = 0
    unsupported: int = 0
    recovery_attempts: int = 0
    results: dict = field(default_factory=dict)
    waits: int = 0
    waits_capped: int = 0
    last: dict | None = None
    last_at: float | None = None
    last_wait_ms: int | None = None
    last_error: str | None = None

    def record(self, report: dict) -> None:
        if report.get("event") == "wait":
            self.waits += 1
            self.waits_capped += bool(report.get("capped"))
            self.last_wait_ms = report.get("waited_ms")
            return
        result = str(report.get("result"))
        self.results[result] = self.results.get(result, 0) + 1
        self.last = {k: report.get(k) for k in (
            "result", "source", "reason", "auth_error", "status", "prompt_n", "cache_n", "prefill_ms", "wall_ms",
        ) if report.get(k) is not None}
        self.last_at = time.time()

    def note_error(self, err: str) -> None:
        self.last_error = err[:300]

    def health(self) -> dict:
        return {
            "enabled": True,
            "requested": self.requested,
            "debounced": self.debounced,
            "sent": self.sent,
            "skipped": self.skipped,
            "unsupported": self.unsupported,
            "results": dict(self.results),
            "last": self.last,
            "last_at": self.last_at,
            "waits": self.waits,
            "waits_capped": self.waits_capped,
            "last_wait_ms": self.last_wait_ms,
            "recovery_attempts": self.recovery_attempts,
            "last_error": self.last_error,
        }


def wants_pi(source: str, user_content, conversation) -> bool:
    """Whether a turn runs on pi: voice/text only, never images or vision threads."""
    return (
        settings.pi_brain.enabled
        and source in ("voice", "text")
        and user_content is None
        and not getattr(conversation, "has_images", False)
    )


async def stream_pi_turn(
    session,
    user_text: str,
    *,
    source: str = "voice",
    status_callback=None,
) -> AsyncGenerator[str, None]:
    """Run one turn on pi, yielding sentences of the spoken answer."""
    from agent import _build_memory_block, _style_directive

    state = session.state
    manager: PiProcessManager = session.ws.app.state.pi_brain
    history_session = state.history_session
    conversation = state.conversation
    conv_id = history_session.conv_id

    prior = [m for m in conversation.get_messages() if m.get("role") in ("user", "assistant")]
    conversation.add_user(user_text)
    conversation.trim()

    memory = ""
    in_doc_chat = getattr(state, "doc_chat_id", None) is not None
    try:
        # Not in a Reader chat: its document is outsider text that never taints, so
        # memory facts beside it would be private data the guard cannot see.
        if not in_doc_chat:
            memory = await _build_memory_block(
                getattr(history_session, "db_path", None), user_text,
                first_turn=not prior, current_conv_id=conv_id,
            )
    except Exception:
        log.warning("Memory injection failed; pi turn proceeds without memory", exc_info=True)

    proc, fresh = await manager.get(conv_id)
    # A process that has had no turn holds no history, whether this call started it
    # or a warm trigger did (request_warm(start=True) starts processes ahead of turns).
    seed = ""
    resuming = proc.turns == 0 and proc.resumed_from is not None
    if resuming:
        # The session has the conversation up to resumed_from; replay only what came after.
        prior = await asyncio.to_thread(manager.sessions.messages_after, conv_id, proc.resumed_from)
        if prior and prior[-1] == {"role": "user", "content": user_text}:
            prior.pop()  # this turn's own message, already recorded
        if status_callback:
            await status_callback(RESUMING_STATUS)
    if proc.turns == 0 and (prior or not resuming):
        try:
            private = conversation_read_private(history_session.conn, conv_id, manager.cfg.launcher)
        except Exception:
            log.warning("Could not check conversation %s for private reads; seeding it as private", conv_id, exc_info=True)
            private = True
        seed = build_seed(prior, private=private, **(
            {"title": "Also said in this conversation since your last reply"} if resuming else {}))
    context = ""
    if getattr(state, "doc_chat_id", None) is not None:
        from local_tool_reader_lookup import place_context
        try:
            # A follow-up ("what about the rest of it?") names little: search with the one before too.
            earlier = next((m.get("content") for m in reversed(prior) if m.get("role") == "user"
                            and isinstance(m.get("content"), str)), "")
            context = place_context(history_session.conn, state.doc_chat_id, state.doc_chat_position,
                                    question=user_text, earlier=earlier)
            state.doc_chat_position = None  # sent per turn by the panel; without one, the saved place
        except Exception:
            log.warning("Reader chat context failed; the turn proceeds without it", exc_info=True)
    style = _style_directive(source, math=getattr(state, "renders_math", False) is True)
    message = build_prompt(user_text, f"{style}\n{now_line()}", memory, seed, context)

    async with proc.lock:
        proc.last_used = time.monotonic()
        proc.turns += 1
        events = proc.subscribe()
        settled = False
        answer_parts: list[str] = []
        rounds = 0
        tool_args: dict[str, dict] = {}
        started = time.monotonic()
        unbind_tools = manager.bind_tools(proc, session)
        # A conversation with a chosen model (a Reader chat's doc_chat_model, the agent's
        # chat_model) tries it first (PREFERRED); a failure there moves the turn onto the
        # shared chain without counting against the shared hop.
        preferred = manager.preferred.get(conv_id)
        hop_idx = PREFERRED if preferred else manager.failover.current()
        tools_ran = False  # a tool has executed: its result is in pi's session, never re-run it
        prompt_sent = False
        deadline = started + settings.pi_brain.turn_timeout_s
        silence = getattr(settings.pi_brain, "silence_timeout_s", 30.0)
        first_budget = max(silence, getattr(settings.pi_brain, "first_output_timeout_s", 60.0))
        first_budget += proc.resumed_tokens / RESUME_TOKENS_PER_S  # 0 once it has answered
        tool_budget = getattr(settings.pi_brain, "tool_timeout_s", 120.0)
        steer_round = settings.pi_brain.steer_round
        max_rounds = settings.pi_brain.max_rounds
        compaction_budget = settings.pi_brain.compaction_timeout_s
        compaction_announced = False
        tried: set[int] = set()
        pending_ui: str | None = None  # a confirm pi is waiting on

        async def announce_compaction() -> None:
            nonlocal compaction_announced
            if status_callback and not compaction_announced:
                compaction_announced = True
                await status_callback(COMPACTING_STATUS)

        async def drain(ev: dict) -> None:
            """Bookkeeping for events that arrive while a failed run is being stopped."""
            nonlocal tools_ran, rounds
            t = ev.get("type")
            if t == "tool_execution_start":
                tools_ran = True
                tool_args[ev.get("toolCallId", "")] = ev.get("args") or {}
            elif t == "tool_execution_end":
                tools_ran = True
                await _record_tool(history_session, ev, tool_args.pop(ev.get("toolCallId", ""), {}))
            elif t == "turn_end":
                rounds += 1
            elif t == "extension_ui_request" and ev.get("method") in ("select", "confirm", "input", "editor"):
                await proc.respond_ui(ev.get("id"), cancelled=True)  # a dialog would block settling

        try:
            while True:  # one pass per model hop
                hop = preferred[0] if hop_idx == PREFERRED else manager.failover.hops[hop_idx]
                tried.add(hop_idx)
                state.pi_hop = hop  # what run_turn records and answered_by / doc_chat_answered_by show
                generation = manager.failover.generation
                settled = True  # nothing is running until a prompt is on its way
                provider_error: str | None = None
                try:
                    if getattr(proc, "model", hop) != hop:
                        await proc.use_model(hop)
                    if hop_idx == PREFERRED or getattr(proc, "thinking", None) is not None:
                        await proc.use_thinking(preferred[1] if hop_idx == PREFERRED else None)
                    if prompt_sent:
                        # pi's session already holds Dave's message (and any tool results);
                        # RPC has no "continue", so a short note stands in for it.
                        if answer_parts:
                            outgoing = SPOKEN_RESUME_TEMPLATE.format(spoken=" ".join(answer_parts))
                        else:
                            outgoing = RESUME_AFTER_TOOLS_MESSAGE if tools_ran else RESUME_MESSAGE
                    else:
                        outgoing = message
                    # From here pi may be running (or about to), even if the ack never comes:
                    # a cancel or timeout during it must still reach the abort in `finally`.
                    settled = False
                    resp = await _send_prompt(proc, outgoing, compaction_budget, announce_compaction)
                    if not resp.get("success"):
                        settled = True
                        raise PiTurnError(f"pi rejected the prompt: {resp.get('error')}")
                    if (resp.get("data") or {}).get("disposition") == "handled":
                        settled = True
                        return
                    prompt_sent = True
                    tools_running = 0
                    tool_until_budget = tool_budget
                    empty_output = False  # a "length" stop with nothing in it
                    got_output = False  # the model has not produced anything for this request yet
                    answered = False  # the latest assistant message was a final answer
                    steered = False
                    compacting = False
                    # The silence watchdog: pi's own timeouts are minutes long, so a hop that
                    # accepts the request and never generates (a "zombie") would hold the
                    # turn. Any streaming event, thinking included, resets it; it is off
                    # while a tool runs and while Dave is being asked to confirm.
                    def arm() -> float:
                        # The first output of an attempt may wait out a warm and a cold prefill.
                        return time.monotonic() + (silence if got_output else first_budget)

                    quiet_until: float | None = arm()
                    while True:
                        now = time.monotonic()
                        remaining = deadline - now
                        if remaining <= 0:
                            raise PiTurnError("pi turn timed out")
                        try:
                            ev = events.get_nowait()
                        except asyncio.QueueEmpty:
                            wait = remaining if quiet_until is None else min(remaining, max(quiet_until - now, 0.001))
                            try:
                                ev = await asyncio.wait_for(events.get(), wait)
                            except asyncio.TimeoutError:
                                if quiet_until is not None and time.monotonic() >= quiet_until and tools_running:
                                    raise ToolTimeout(f"a tool ran longer than {tool_until_budget:g}s") from None
                                if quiet_until is not None and time.monotonic() >= quiet_until and compacting:
                                    if answered:
                                        # Dave has his answer; only the housekeeping after it is stuck.
                                        log.warning("pi: compaction ran past %gs after the answer; stopping it",
                                                    compaction_budget)
                                        if not await _stop_run(proc, events, drain):
                                            await manager.discard(conv_id)
                                        settled = True
                                        break
                                    raise HopFailure(
                                        "timeout", f"compaction on {hop} ran longer than {compaction_budget:g}s",
                                    ) from None
                                if quiet_until is not None and time.monotonic() >= quiet_until:
                                    budget = silence if got_output else first_budget
                                    raise HopFailure("timeout", f"no output from {hop} for {budget:g}s") from None
                                raise PiTurnError("pi turn timed out") from None
                        etype = ev.get("type")
                        if etype in PROGRESS_EVENTS and not tools_running:
                            # The echo of the system/user message is not the model's output.
                            # pi announces the assistant message ("start") as soon as the request
                            # is sent, before the server has produced anything.
                            if (
                                etype == "message_update"
                                and (ev.get("assistantMessageEvent") or {}).get("type") != "start"
                            ) or (etype == "message_end" and (ev.get("message") or {}).get("role") == "assistant"):
                                got_output = True
                            quiet_until = arm()
                        if etype == "_exit":
                            raise PiTurnError(f"pi process exited mid-turn ({proc.stderr_tail()[:200]})")
                        if etype == "message_end":
                            msg = ev.get("message") or {}
                            if msg.get("role") != "assistant":
                                continue
                            stop = msg.get("stopReason")
                            answered = False
                            if stop == "error":
                                provider_error = msg.get("errorMessage") or "provider error"
                            elif stop in ("stop", "length"):
                                provider_error = None
                                text = message_text(msg).strip()
                                has_tool_call = any(
                                    isinstance(b, dict) and b.get("type") == "toolCall"
                                    for b in (msg.get("content") if isinstance(msg.get("content"), list) else [])
                                )
                                if stop == "length" and not text and not has_tool_call:
                                    # max_tokens spent on reasoning (docs/runbooks/model-routing.md, gemma4): nothing to say.
                                    empty_output = True
                                answered = bool(text) and not has_tool_call
                                if text:
                                    answer_parts.append(text)
                                    for sentence in split_sentences(text):
                                        yield sentence
                                    if not tools_running:
                                        quiet_until = arm()
                        elif etype == "tool_execution_start":
                            tools_running += 1
                            tools_ran = True  # a started tool may already have had side effects
                            factor = SUBAGENT_TOOL_BUDGET_FACTOR if ev.get("toolName") == "subagent" else 1
                            tool_until_budget = max(tool_until_budget if tools_running > 1 else 0, tool_budget * factor)
                            quiet_until = time.monotonic() + tool_until_budget
                            tool_args[ev.get("toolCallId", "")] = ev.get("args") or {}
                            if status_callback:
                                await status_callback(f"{tool_label(ev.get('toolName', ''))}...")
                        elif etype == "tool_execution_end":
                            tools_running = max(0, tools_running - 1)
                            tools_ran = True
                            got_output = True  # the next request is on the silence limit
                            quiet_until = arm() if not tools_running else time.monotonic() + tool_until_budget
                            await _record_tool(history_session, ev, tool_args.pop(ev.get("toolCallId", ""), {}))
                        elif etype == "turn_end":
                            rounds += 1
                            if answered:
                                if steered or rounds >= max_rounds:
                                    # The steer can reach pi while it is already writing the answer;
                                    # pi would then deliver it afterwards and answer a second time.
                                    if not await _stop_run(proc, events, drain):
                                        await manager.discard(conv_id)
                                    settled = True
                                    break
                            elif rounds >= max_rounds:
                                if not await _stop_run(proc, events, drain):
                                    await manager.discard(conv_id)
                                settled = True
                                answer_parts.append(ROUND_CAP_REPLY)
                                yield ROUND_CAP_REPLY
                                break
                            elif rounds >= steer_round and not steered:
                                steered = True
                                await proc.command("steer", message=STEER_MESSAGE)
                        elif etype == "compaction_start":
                            compacting = True
                            quiet_until = time.monotonic() + compaction_budget
                            await announce_compaction()
                        elif etype == "compaction_end":
                            compacting = False
                            got_output = False  # the shortened context is a cold prefill
                            quiet_until = arm()
                        elif etype == "extension_ui_request":
                            pending_ui = ev.get("id") if ev.get("method") == "confirm" else None
                            async for sentence in _handle_ui_request(session, proc, ev):
                                yield sentence
                            pending_ui = None
                            quiet_until = arm() if not tools_running else time.monotonic() + tool_until_budget
                        elif etype == "auto_retry_end" and ev.get("success") is False:
                            provider_error = ev.get("finalError") or provider_error
                        elif etype == "agent_settled":
                            settled = True
                            break
                    if provider_error and not answer_parts:
                        raise HopFailure(classify_provider_error(provider_error), provider_error)
                    if empty_output and not answer_parts:
                        raise HopFailure("empty_output", f"{hop} stopped at its token limit with no answer")
                    if provider_error:
                        # Text was already spoken, so the turn ends on it; but the hop broke, and
                        # the next conversation should hear about that before it hits it too.
                        kind = classify_provider_error(provider_error)
                        if hop_idx == PREFERRED:
                            log.warning("pi: %s (chosen model) broke after answering: %s", hop, provider_error[:200])
                        elif kind == "context_overflow":
                            manager.failover.note_local(hop_idx, kind, provider_error)
                        else:
                            manager.failover.fail(hop_idx, kind, provider_error, generation)
                    proc.resumed_tokens = 0  # the reopened context is in the model's cache now
                    break  # the turn is answered
                except ToolTimeout as exc:
                    log.error("pi: %s; stopping the turn", exc)
                    if not settled and proc.alive and not await _stop_run(proc, events, drain):
                        await manager.discard(conv_id)
                    settled = True
                    manager.record_failure(str(exc))
                    answer_parts.append(TOOL_TIMEOUT_REPLY)
                    yield TOOL_TIMEOUT_REPLY
                    break
                except HopFailure as failure:
                    if not settled and proc.alive:
                        if not await _stop_run(proc, events, drain):
                            await manager.discard(conv_id)
                            raise PiTurnError(f"pi would not stop after {hop} failed: {failure}") from failure
                        settled = True
                    if hop_idx == PREFERRED:
                        log.warning("pi: %s (chosen model) failed (%s: %s); trying the shared chain",
                                    hop, failure.kind, failure.reason[:200])
                        hop_idx = manager.failover.current()
                        if status_callback:
                            await status_callback("Trying another model...")
                        continue
                    if failure.kind == "empty_output":
                        # Also about the request (the token budget), not the hop's health.
                        manager.failover.note_local(hop_idx, failure.kind, failure.reason)
                        untried = [i for i in range(len(manager.failover.hops)) if i not in tried]
                        if not untried:
                            break  # nothing left: the "not sure how to respond" fallback speaks
                        log.warning("pi: empty answer from %s; trying %s for this turn",
                                    hop, manager.failover.hops[untried[0]])
                        hop_idx = untried[0]
                        continue
                    if failure.kind == "context_overflow":
                        # About this request, not the hop: the shared hop is left alone, and the
                        # turn moves to a hop with a bigger window than the one that refused it.
                        manager.failover.note_local(hop_idx, failure.kind, failure.reason)
                        next_idx = _larger_context_hop(manager, hop_idx, tried)
                        if next_idx is None:
                            log.error("pi: context overflow on %s and no larger hop to try: %s", hop, failure.reason[:200])
                            answer_parts.append(CONTEXT_OVERFLOW_REPLY)
                            yield CONTEXT_OVERFLOW_REPLY
                            break
                        log.warning("pi: context overflow on %s; trying %s for this turn",
                                    hop, manager.failover.hops[next_idx])
                        hop_idx = next_idx
                        if status_callback:
                            await status_callback("Trying a model with a bigger context...")
                        continue
                    next_idx = manager.failover.fail(hop_idx, failure.kind, failure.reason, generation)
                    if next_idx is None:
                        if resuming and failure.kind == "client_error":
                            await manager.abandon_session(conv_id, "every model refused it after reopening")
                        raise PiTurnError(f"every model failed; last, {failure}") from failure
                    hop_idx = next_idx
                    if status_callback:
                        await status_callback("Trying another model...")
        except PiTurnError as exc:
            manager.record_failure(str(exc))
            manager.schedule_recovery()
            if not proc.alive:
                if resuming and manager.processes.get(conv_id) is proc:
                    await manager.abandon_session(conv_id, "pi died on it after reopening")
                await manager.discard(conv_id)
            raise
        except asyncio.TimeoutError as exc:
            manager.record_failure("pi turn timed out")
            raise PiTurnError("pi turn timed out") from exc
        finally:
            if pending_ui is not None:
                # Cancelled while a confirm was pending: pi must not wait on a dialog nobody sees.
                session.state.pending_confirm = None
                await proc.respond_ui(pending_ui, cancelled=True)
            if not settled and proc.alive:
                # Barge-in, reset or error mid-turn: stop pi before the next prompt.
                try:
                    await _abort(proc)
                except Exception:
                    log.warning("pi abort failed; discarding the process", exc_info=True)
                    await manager.discard(conv_id)
            unbind_tools()
            proc.unsubscribe()
            proc.last_used = time.monotonic()
            log.info(
                "pi turn: %.2fs, %d round(s), %s, process %s",
                time.monotonic() - started, rounds,
                "settled" if settled else "aborted", "fresh" if fresh else "warm",
            )

    clean = " ".join(answer_parts).strip()
    if not clean:
        clean = "I'm not sure how to respond to that."
        yield clean
    conversation.add_assistant(clean)


async def _handle_ui_request(session, proc: PiRpcProcess, ev: dict) -> AsyncGenerator[str, None]:
    """Answer an extension dialog. Only ``confirm`` is put to Dave; others are dismissed."""
    rid = ev.get("id")
    if ev.get("method") != "confirm":
        if ev.get("method") in ("select", "input", "editor"):
            await proc.respond_ui(rid, cancelled=True)
        return
    title = str(ev.get("title") or "Confirm?")
    detail = str(ev.get("message") or "")
    question = f"Before I go ahead: {_describe_confirm(title, detail)} Shall I? "
    await session.send_payload({"type": "confirm_request", "title": title, "message": detail})
    yield question
    # The question is its own reply; what follows Dave's answer is the next one.
    commit = getattr(session, "commit_reply_so_far", None)
    if commit:
        await commit()
    fut = asyncio.get_running_loop().create_future()
    session.state.pending_confirm = fut
    # The question has been spoken; re-arm the client's mic for the answer.
    await session.send_json("status", "audio_done")
    try:
        answer = await asyncio.wait_for(fut, settings.pi_brain.confirm_timeout_s)
    except asyncio.TimeoutError:
        answer = False
    finally:
        session.state.pending_confirm = None
    await proc.respond_ui(rid, confirmed=bool(answer))
    await session.send_json("status", "Working..." if answer else "Cancelled.")


def _describe_confirm(title: str, detail: str) -> str:
    """A speakable version of octavius-guard's confirm: the action and EVERY argument.

    Ids and target fields are read out, not just model-written text, so Dave hears
    which task changes and how. Long values are shortened but every key is named;
    the full JSON goes to the client in ``confirm_request``.
    """
    action = title.removeprefix("Allow ").rstrip("?").replace("_", " ")
    try:
        args = json.loads(detail)
    except (json.JSONDecodeError, TypeError):
        args = None
    if not isinstance(args, dict):
        return f"{action}, with arguments I can't read aloud; check the screen."
    parts = []
    for key, value in args.items():
        text = value if isinstance(value, str) else json.dumps(value)
        if len(text) > CONFIRM_VALUE_CHARS:
            text = text[:CONFIRM_VALUE_CHARS] + f"… ({len(text)} characters)"
        parts.append(f"{key.replace('_', ' ')} {text!r}" if isinstance(value, str) else f"{key.replace('_', ' ')} {text}")
    return f"{action}: {'; '.join(parts)}." if parts else f"{action}."


async def _record_tool(history_session, ev: dict, args: dict) -> None:
    """Record a pi tool call the way agent.py records its own."""
    if history_session is None:
        return
    result = ev.get("result") or {}
    text = message_text(result) if isinstance(result, dict) else str(result)
    name = ev.get("toolName", "")
    server = name.split("__")[1] if name.startswith("mcp__") else "pi"
    try:
        msg_id = await history_session.add_message_async(
            role="tool", content=text[:500], model=None, latency_ms=ev.get("durationMs"),
        )
        history_session.add_tool_call(
            message_id=msg_id,
            tool_name=name,
            server_name=server,
            arguments=args,
            status="error" if ev.get("isError") else "success",
            result_summary=text[:500],
            result_size=len(text),
            duration_ms=ev.get("durationMs"),
        )
    except Exception:
        log.warning("Recording pi tool call failed", exc_info=True)
