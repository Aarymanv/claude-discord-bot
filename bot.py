"""An interactive Discord bot that chats using the Claude API.

* Replies stream live: the message fills in word by word as Claude writes it.
* While Claude thinks, an animated status shows the elapsed time and a live
  summary of what it is thinking about.
* A Stop button while it writes; Regenerate / Continue / Shorter / New chat /
  Delete buttons on the finished reply.
* /settings picks the model, effort and tools for the channel.
* Memory is saved to disk and survives restarts. Long chats are compressed
  into a summary instead of forgotten. /clear starts a new chat (the old one is
  saved), /chats goes back to an earlier chat, /compress compresses by hand.

The bot answers when it is @mentioned, when someone replies to one of its
messages, and in DMs. Slash commands: /ask, /settings, /clear, /chats,
/compress, /help.
Run: python bot.py   (see README.md for setup)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Awaitable, Callable

import anthropic
import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv(override=True)  # .env wins over keys set elsewhere in Windows

# ── Settings ────────────────────────────────────────────────────────────────
DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN", "")
DEFAULT_MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
DEFAULT_EFFORT = os.environ.get("CLAUDE_EFFORT", "low")  # low = quickest replies
FAST_MODE = os.environ.get("CLAUDE_FAST_MODE", "0").lower() in ("1", "true", "yes")
# Server allowlist: comma-separated server IDs. Empty = every server may use the bot.
ALLOWED_SERVERS = {int(x) for x in os.environ.get("ALLOWED_SERVERS", "").replace(" ", "").split(",") if x}
ALLOW_DMS = os.environ.get("ALLOW_DMS", "1").lower() in ("1", "true", "yes")
# 1 = anyone may change /settings and switch models; 0 = only people with Manage Server.
SETTINGS_ANYONE = os.environ.get("SETTINGS_ANYONE", "0").lower() in ("1", "true", "yes")
# Memory: one JSON file per channel in this folder, so chats survive restarts.
MEMORY_DIR = Path(os.environ.get("MEMORY_DIR", Path(__file__).resolve().parent / "memory"))
# When a chat grows past about this many tokens, older messages are compressed into a summary.
COMPRESS_AFTER_TOKENS = int(os.environ.get("COMPRESS_AFTER_TOKENS", "60000"))
KEEP_RECENT = int(os.environ.get("KEEP_RECENT_MESSAGES", "10"))  # kept word for word after compressing
MAX_SAVED_CHATS = int(os.environ.get("MAX_SAVED_CHATS", "0"))  # saved chats per channel; 0 = no limit
COMPRESS_CHUNK_TOKENS = 150_000  # a very long log (e.g. /reread) is compressed in pieces of this size
EDIT_INTERVAL = float(os.environ.get("EDIT_INTERVAL_SECONDS", "1.0"))
WEB_TOOLS = os.environ.get("WEB_TOOLS", "1").lower() in ("1", "true", "yes")
CODE_EXECUTION = os.environ.get("CODE_EXECUTION", "1").lower() in ("1", "true", "yes")
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "You are a friendly, concise assistant in a Discord server. "
    "Several people may talk to you in one channel; each user message starts "
    "with the speaker's name in square brackets. Use Discord markdown. "
    "Keep answers short unless asked for detail.",
)
# Off (or SYSTEM_PROMPT=none) = raw Claude: no system prompt at all. /settings toggles it per channel.
USE_SYSTEM_PROMPT = (
    os.environ.get("USE_SYSTEM_PROMPT", "1").lower() in ("1", "true", "yes")
    and SYSTEM_PROMPT.strip().lower() not in ("", "none")
)

MODELS = {  # id -> (emoji, label, description). All take the same request shape and every effort level.
    "claude-fable-5-2": ("👑", "Fable 5.2", "Most capable, most expensive ($8/$40 per M tokens)"),
    "claude-opus-5-5": ("💎", "Opus 5.5", "Smartest everyday model ($4/$20)"),
    "claude-opus-5": ("🔷", "Opus 5", "Previous Opus ($5/$25)"),
    "claude-sonnet-5-5": ("🎵", "Sonnet 5.5", "Fast and smart ($2/$10)"),
    "claude-sonnet-5": ("🎶", "Sonnet 5", "Previous Sonnet ($2/$10)"),
    "claude-haiku-5-5": ("🍃", "Haiku 5.5", "Fastest and cheapest ($0.10/$0.50)"),
}
EFFORTS = {  # effort -> (emoji, label, description)
    "low": ("⚡", "Fast", "Quick answers, light thinking"),
    "medium": ("⚖️", "Balanced", "Thinks a bit more"),
    "high": ("🧠", "Deep", "Thinks hard, slower"),
    "xhigh": ("🔬", "Extra deep", "Best for hard coding and research"),
    "max": ("🚀", "Max", "Thinks as long as it needs, slowest and priciest"),
}
# Models that support the server-side refusal fallback.
FALLBACK_MODELS = {"claude-fable-5-2", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
# Models with fast mode (faster output at a higher price): Opus 5.5 2x, Fable 5.2 2x.
FAST_MODELS = {"claude-opus-5-5", "claude-fable-5-2"}

# Tools that run on Anthropic's servers (nothing runs on your computer).
WEB_TOOL_DEFS = [
    {"type": "web_search_20260318", "name": "web_search"},
    {"type": "web_fetch_20260318", "name": "web_fetch"},
]
CODE_TOOL_DEFS = [{"type": "code_execution_20260521", "name": "code_execution"}]

ACTIVITY = {  # server tool name -> status shown while it runs
    "web_search": "🔎 Searching the web",
    "web_fetch": "📄 Reading a page",
    "code_execution": "🧮 Running code",
    "bash_code_execution": "🧮 Running code",
    "text_editor_code_execution": "🧮 Writing code",
}

CHUNK_LIMIT = 1800  # Discord allows 2000 characters; leave room for the footer
MOON = list("🌑🌒🌓🌔🌕🌖🌗🌘")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("claude-bot")

# Resolves ANTHROPIC_API_KEY, or the profile from `ant auth login`.
claude = anthropic.AsyncAnthropic()


# ── Conversation state (saved to disk) ──────────────────────────────────────
SETTING_FIELDS = ("model", "effort", "use_system", "web", "code", "fast")

COMPRESS_PROMPT = """Below is an earlier part of a Discord chat between users and you (the assistant).
Write a compressed memory of it that you will rely on later instead of the full log. Keep every
fact that might matter: who said what (by name), people's preferences and details about them,
decisions, answers you gave, numbers, links, code, open questions and unfinished tasks. Drop
small talk and repetition. Use short bullet points grouped by topic. If a previous memory is
included, merge it in, so the result is one complete memory. Reply with the memory only."""


def new_chat_record(history: list | None = None, summary: str = "", title: str = "") -> dict:
    now = time.time()
    return {"id": uuid.uuid4().hex[:8], "title": title, "created": now, "updated": now,
            "summary": summary, "history": history or []}


def chat_title(text: str) -> str:
    text = text.split("]: ", 1)[-1]  # drop the "[name]: " prefix
    return " ".join(text.split())[:60] or "Untitled chat"


@dataclass
class Conversation:
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    use_system: bool = USE_SYSTEM_PROMPT
    web: bool = WEB_TOOLS
    code: bool = CODE_EXECUTION
    fast: bool = FAST_MODE
    channel_id: int | None = None
    persist: bool = False  # False for one-off /ask questions
    chat: dict = field(default_factory=new_chat_record)  # the current chat
    archive: list[dict] = field(default_factory=list)  # earlier chats, newest first
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_view: "ReplyView | None" = None
    last_message_ids: list[int] = field(default_factory=list)  # the newest reply (has the buttons)
    last_requester_id: int = 0

    # -- the current chat
    @property
    def history(self) -> list[dict]:
        return self.chat["history"]

    def settings_copy(self) -> "Conversation":
        conv = Conversation(**{f: getattr(self, f) for f in SETTING_FIELDS})
        conv.channel_id = self.channel_id
        return conv

    def add_user(self, name: str, text: str) -> None:
        if not self.chat["title"]:
            self.chat["title"] = chat_title(text)
        self.history.append({"role": "user", "content": f"[{name}]: {text}"})

    def api_messages(self) -> list[dict]:
        """What is sent to Claude: the compressed memory (if any), then the recent messages."""
        msgs = []
        if self.chat["summary"]:
            msgs.append({"role": "user", "content": "[Memory of our earlier conversation]\n" + self.chat["summary"]})
        msgs += self.history
        return msgs

    def approx_tokens(self) -> int:
        return (len(self.chat["summary"]) + sum(len(m["content"]) for m in self.history)) // 4

    # -- switching chats
    def start_new_chat(self, keep_old: bool = True) -> None:
        if keep_old and (self.history or self.chat["summary"]):
            self.chat["updated"] = time.time()
            self.archive.insert(0, self.chat)
            if MAX_SAVED_CHATS > 0:
                del self.archive[MAX_SAVED_CHATS:]
        self.chat = new_chat_record()

    def switch_to(self, chat_id: str) -> dict | None:
        for i, old in enumerate(self.archive):
            if old["id"] == chat_id:
                self.archive.pop(i)
                self.start_new_chat(keep_old=True)
                self.chat = old
                return old
        return None

    def delete_saved(self, chat_id: str) -> dict | None:
        for i, old in enumerate(self.archive):
            if old["id"] == chat_id:
                return self.archive.pop(i)
        return None

    # -- compression
    async def compress(self, keep: int = KEEP_RECENT, progress=None) -> int:
        """Summarize all but the last `keep` messages into the chat's memory.

        A very long log is done in pieces, each merged into the memory. `progress(done, total)`
        is awaited after each piece. Returns how many messages were compressed.
        """
        cut = len(self.history) - keep
        while 0 < cut < len(self.history) and self.history[cut]["role"] != "user":
            cut += 1  # the kept part must start with a user message
        if cut <= 0:
            return 0
        total, done = cut, 0
        while done < total:
            size, end = 0, 0
            for m in self.history[: total - done]:
                size += len(m["content"]) // 4
                if size > COMPRESS_CHUNK_TOKENS and end:
                    break
                end += 1
            piece = self.history[:end]
            summary = await self._summarize(piece)
            if summary is None:
                break
            self.chat["summary"] = summary
            del self.history[:end]
            done += end
            self.save()
            if progress:
                await progress(done, total)
        return done

    async def _summarize(self, piece: list[dict]) -> str | None:
        log_text = "\n\n".join(f"{m['role'].upper()}: {m['content']}" for m in piece)
        previous = f"PREVIOUS MEMORY:\n{self.chat['summary']}\n\n" if self.chat["summary"] else ""
        kwargs = dict(
            model=self.model,
            max_tokens=32000,
            messages=[{"role": "user", "content": f"{COMPRESS_PROMPT}\n\n{previous}CHAT LOG:\n{log_text}"}],
            output_config={"effort": "low"},
        )
        if self.model in FALLBACK_MODELS:
            kwargs["betas"] = ["server-side-fallback-2026-07-01"]
            kwargs["fallbacks"] = "default"
        try:
            async with claude.beta.messages.stream(**kwargs) as stream:
                response = await stream.get_final_message()
        except anthropic.APIError:
            log.exception("Compressing memory failed")
            return None
        summary = "".join(b.text for b in response.content if b.type == "text").strip()
        if response.stop_reason in ("refusal", "max_tokens") or not summary:
            log.warning("Compressing memory gave no usable summary (%s)", response.stop_reason)
            return None
        return summary

    # -- buttons on the newest reply
    async def retire_buttons(self) -> None:
        """Remove the buttons from the previous reply; only the newest has them."""
        view, ids = self.last_view, self.last_message_ids
        self.last_view, self.last_message_ids = None, []
        if view is not None:
            view.stop()
        if ids and self.channel_id is not None:
            try:
                await bot.get_partial_messageable(self.channel_id).get_partial_message(ids[-1]).edit(view=None)
            except Exception:  # noqa: BLE001 - only cosmetic; never let it break a reply
                log.debug("Could not remove old buttons", exc_info=True)

    # -- saving and loading
    def path(self) -> Path:
        return MEMORY_DIR / f"{self.channel_id}.json"

    def save(self) -> None:
        if not self.persist or self.channel_id is None:
            return
        self.chat["updated"] = time.time()
        data = {
            "settings": {f: getattr(self, f) for f in SETTING_FIELDS},
            "chat": self.chat,
            "archive": self.archive,
            "last_message_ids": self.last_message_ids,
            "last_requester_id": self.last_requester_id,
        }
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        tmp = self.path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path())  # never leaves a half-written file

    @classmethod
    def load(cls, channel_id: int) -> "Conversation":
        conv = cls(channel_id=channel_id, persist=True)
        path = conv.path()
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                for f, value in data.get("settings", {}).items():
                    if f in SETTING_FIELDS:
                        setattr(conv, f, value)
                if conv.model not in MODELS:
                    conv.model = DEFAULT_MODEL
                conv.chat = data.get("chat") or new_chat_record()
                conv.archive = data.get("archive", [])
                conv.last_message_ids = data.get("last_message_ids", [])
                conv.last_requester_id = data.get("last_requester_id", 0)
            except (OSError, ValueError):
                log.exception("Could not read %s; starting with empty memory", path)
        return conv


conversations: dict[int, Conversation] = {}


def get_conv(channel_id: int) -> Conversation:
    if channel_id not in conversations:
        conversations[channel_id] = Conversation.load(channel_id)
    return conversations[channel_id]


# ── Text helpers ────────────────────────────────────────────────────────────
def split_message(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split text into Discord-sized chunks, keeping code blocks intact."""
    raw = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        raw.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        raw.append(text)

    chunks, in_code = [], False
    for chunk in raw:
        if in_code:
            chunk = "```\n" + chunk
        in_code = chunk.count("```") % 2 == 1
        if in_code:
            chunk += "\n```"
        chunks.append(chunk)
    return chunks or [""]


def status_text(elapsed: float, frame: int, thinking: str, activity: str | None = None) -> str:
    lines = [f"{MOON[frame % len(MOON)]} **{activity or 'Thinking'}…** `{elapsed:.0f}s`"]
    snippet = " ".join(thinking.split())
    if snippet:
        if len(snippet) > 160:
            snippet = "…" + snippet[-160:]
        lines.append(f"-# 💭 *{discord.utils.escape_markdown(snippet)}*")
    return "\n".join(lines)


def footer(
    model: str, effort: str, think_s: float | None, total_s: float, stopped: bool, searches: int = 0, fast: bool = False
) -> str:
    emoji, label, _ = EFFORTS.get(effort, ("", effort, ""))
    parts = [MODELS.get(model, ("", model))[1], f"{emoji} {label}"]
    if fast:
        parts.append("🏎️ fast mode")
    if searches:
        parts.append(f"🔎 {searches} search{'es' if searches > 1 else ''}")
    if think_s is not None:
        parts.append(f"thought {think_s:.1f}s")
    parts.append(f"{total_s:.1f}s total")
    if stopped:
        parts.append("⏹️ stopped")
    return "\n-# " + " · ".join(parts)


def request_kwargs(conv: Conversation, messages: list, container_id: str | None) -> dict:
    system = SYSTEM_PROMPT + f"\n\nToday's date is {date.today():%A, %B %d, %Y}."
    if conv.web:
        system += (
            " You can search the web and read web pages: use them for anything current or live"
            " (news, prices, scores, weather) or that you are unsure about."
        )
    if conv.code:
        system += " You can run code in a sandbox for calculations and data work."
    kwargs = dict(
        model=conv.model,
        max_tokens=64000,  # streamed, so a high cap is safe; deep efforts need the room
        messages=messages,
        thinking={"type": "adaptive", "display": "summarized"},  # summary feeds the animation
        output_config={"effort": conv.effort},
        cache_control={"type": "ephemeral"},  # caches the growing history
    )
    if conv.use_system:
        kwargs["system"] = system
    if conv.model in FALLBACK_MODELS:
        # If a safety classifier declines, the API retries on a fallback model.
        kwargs["betas"] = ["server-side-fallback-2026-07-01"]
        kwargs["fallbacks"] = "default"
    tools = (WEB_TOOL_DEFS if conv.web else []) + (CODE_TOOL_DEFS if conv.code else [])
    if tools:
        kwargs["tools"] = tools
    if container_id:  # keep the same code sandbox when a paused turn resumes
        kwargs["container"] = container_id
    if conv.fast and conv.model in FAST_MODELS:
        kwargs["speed"] = "fast"  # up to 2.5x faster output, at a higher price
    return kwargs


def friendly_error(e: Exception) -> str:
    if isinstance(e, anthropic.AuthenticationError):
        return "⚠️ My Claude credentials are not valid. Ask the bot owner to check them."
    if isinstance(e, anthropic.RateLimitError):
        return "⏳ I'm being rate limited right now. Press 🔄 to try again in a moment."
    if isinstance(e, anthropic.APIStatusError):
        return f"⚠️ Claude API error ({e.status_code}). Press 🔄 to retry."
    if isinstance(e, anthropic.APIConnectionError):
        return "⚠️ I couldn't reach the Claude API. Press 🔄 to retry."
    return "⚠️ Something went wrong. Press 🔄 to retry."


# ── Live streaming reply ────────────────────────────────────────────────────
Send = Callable[[str, "discord.ui.View | None"], Awaitable[discord.Message]]


async def stream_reply(conv: Conversation, send: Send, requester_id: int) -> None:
    """Stream Claude's answer into Discord messages, editing them as text arrives.

    Call with conv.lock held. The conversation's last message must be a user turn.
    """
    await conv.retire_buttons()

    stop = asyncio.Event()
    stop_view = StopView(stop)
    start = time.monotonic()
    messages: list[discord.Message] = [await send(status_text(0, 0, ""), stop_view)]
    shown: dict[int, str] = {}  # message id -> content currently shown

    thinking = ""
    answer = ""
    first_text_at: float | None = None
    final: anthropic.types.beta.BetaMessage | None = None
    responses: list = []  # every response of this turn (more than one if it paused)
    activity: str | None = None  # e.g. "🔎 Searching the web: <query>"
    frame = 0

    async def edit(msg: discord.Message, content: str, **kwargs) -> None:
        if shown.get(msg.id) == content and not kwargs:
            return
        try:
            await msg.edit(content=content, **kwargs)
            shown[msg.id] = content
        except discord.NotFound:
            stop.set()  # someone deleted the reply: stop generating
        except discord.HTTPException:
            log.warning("Could not edit message", exc_info=True)

    async def render() -> None:
        nonlocal frame
        if not answer:
            frame += 1
            await edit(messages[-1], status_text(time.monotonic() - start, frame, thinking, activity))
            return
        chunks = split_message(answer)
        while len(messages) < len(chunks):  # overflowed: finish this message, start the next
            i = len(messages) - 1
            await edit(messages[i], chunks[i], view=None)
            messages.append(await send(chunks[i + 1] + " ▌", stop_view))
        busy = f"\n-# {activity}…" if activity else ""
        await edit(messages[-1], chunks[-1] + " ▌" + busy)

    async def consume() -> None:
        nonlocal thinking, answer, first_text_at, final, activity
        msgs = conv.api_messages()
        container_id = None
        for _ in range(100):  # a turn with many tool calls pauses now and then; keep resuming (safety cap only)
            tool_inputs: dict[int, list] = {}  # block index -> [tool name, partial JSON]
            async with claude.beta.messages.stream(**request_kwargs(conv, msgs, container_id)) as stream:
                async for event in stream:
                    if event.type == "content_block_start":
                        block = event.content_block
                        if block.type == "server_tool_use":
                            activity = ACTIVITY.get(block.name, "🛠️ Using a tool")
                            tool_inputs[event.index] = [block.name, ""]
                        elif block.type.endswith("tool_result") and activity:
                            activity = "📚 Reading the results"
                    elif event.type == "content_block_delta":
                        d = event.delta
                        if d.type == "thinking_delta":
                            thinking += d.thinking
                        elif d.type == "text_delta":
                            activity = None
                            if first_text_at is None:
                                first_text_at = time.monotonic()
                            answer += d.text
                        elif d.type == "input_json_delta" and event.index in tool_inputs:
                            tool_inputs[event.index][1] += d.partial_json
                    elif event.type == "content_block_stop" and event.index in tool_inputs:
                        name, raw = tool_inputs.pop(event.index)
                        if "code_execution" in name and "web_search" in raw:
                            activity = ACTIVITY["web_search"]  # searches run through the code tool
                        elif "code_execution" in name and "web_fetch" in raw:
                            activity = ACTIVITY["web_fetch"]
                        with contextlib.suppress(ValueError, AttributeError):
                            args = json.loads(raw or "{}")
                            detail = args.get("query") or args.get("url")
                            if detail and name in ("web_search", "web_fetch"):
                                activity = f"{ACTIVITY[name]}: {str(detail)[:80]}"
                final = await stream.get_final_message()
            responses.append(final)
            if getattr(final, "container", None):
                container_id = final.container.id
            if final.stop_reason != "pause_turn":
                break
            msgs.append({"role": "assistant", "content": final.content})  # resume unchanged

    done = asyncio.Event()

    async def ticker() -> None:
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), EDIT_INTERVAL)
            except asyncio.TimeoutError:
                await render()

    consume_task = asyncio.create_task(consume())
    stop_task = asyncio.create_task(stop.wait())
    ticker_task = asyncio.create_task(ticker())
    stopped, error = False, None
    try:
        await asyncio.wait({consume_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if not consume_task.done():
            stopped = True
            consume_task.cancel()  # closes the stream to Claude
        try:
            await consume_task
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001 - shown to the user, logged here
            log.exception("Claude request failed")
            error = friendly_error(e)
    finally:
        stop_task.cancel()
        done.set()
        await ticker_task

    # Decide the final text.
    if final is not None and not stopped:
        if final.stop_reason == "refusal":
            answer = "Sorry, I can't help with that one."
        else:
            answer = "".join(b.text for r in responses for b in r.content if b.type == "text").strip() or answer
            if final.stop_reason == "max_tokens":
                answer += "\n\n*(cut off: hit the length limit, press ➡️ Continue)*"
    if answer:
        conv.history.append({"role": "assistant", "content": answer})
    # On an error the history still ends with the user turn, so 🔄 retries it.
    sources: dict[str, str] = {}  # url -> title, from the answer's citations
    searches = 0
    for r in responses:
        usage = getattr(r.usage, "server_tool_use", None)
        searches += getattr(usage, "web_search_requests", 0) or 0
        for b in r.content:
            for c in (getattr(b, "citations", None) or []) if b.type == "text" else []:
                url = getattr(c, "url", None)
                if url and url not in sources and len(sources) < 5:
                    sources[url] = (getattr(c, "title", None) or url)[:60]
    source_line = ""
    if sources and not stopped and final is not None and final.stop_reason != "refusal":
        links = " · ".join(
            f"[{discord.utils.escape_markdown(t).replace(']', '')}](<{u}>)" for u, t in sources.items()
        )
        source_line = f"-# 🔗 Sources: {links}"
    shown_text = "\n\n".join(p for p in (answer, source_line, error) if p) or (
        "*(stopped before I wrote anything)*" if stopped else "*(no reply)*"
    )

    view = ReplyView(conv)
    chunks = split_message(shown_text)
    for i, chunk in enumerate(chunks[:-1]):
        if i < len(messages):
            await edit(messages[i], chunk, view=None)
        else:
            messages.append(await send(chunk, None))
    tail = chunks[-1] + footer(
        final.model if final else conv.model,
        conv.effort,
        (first_text_at - start) if first_text_at else None,
        time.monotonic() - start,
        stopped,
        searches,
        conv.fast and (final.model if final else conv.model) in FAST_MODELS,
    )
    if len(messages) >= len(chunks):
        await edit(messages[len(chunks) - 1], tail, view=view)
        for extra in messages[len(chunks):]:  # final text came out shorter
            with contextlib.suppress(discord.HTTPException):
                await extra.delete()
        messages = messages[: len(chunks)]
    else:
        messages.append(await send(tail, view))

    conv.last_view = view
    conv.last_message_ids = [m.id for m in messages]
    conv.last_requester_id = requester_id
    conv.save()

    # Long chat? Compress the older part into a summary now, while nobody is waiting.
    if conv.persist and conv.approx_tokens() > COMPRESS_AFTER_TOKENS:
        n = await conv.compress()
        if n:
            log.info("Compressed %d old messages in channel %s", n, conv.channel_id)


# ── Buttons and menus ───────────────────────────────────────────────────────
class StopView(discord.ui.View):
    def __init__(self, stop_event: asyncio.Event) -> None:
        super().__init__(timeout=None)
        self.stop_event = stop_event

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop_event.set()
        await interaction.response.defer()


def followup_sender(interaction: discord.Interaction) -> Send:
    async def send(content: str, view: discord.ui.View | None) -> discord.Message:
        kwargs = {"view": view} if view is not None else {}
        return await interaction.followup.send(content, wait=True, **kwargs)

    return send


def server_allowed(guild_id: int | None) -> bool:
    if guild_id is None:
        return ALLOW_DMS
    return not ALLOWED_SERVERS or guild_id in ALLOWED_SERVERS


def can_change_settings(interaction: discord.Interaction) -> bool:
    return SETTINGS_ANYONE or interaction.guild is None or interaction.permissions.manage_guild


NO_SETTINGS = "🔒 Only people with the **Manage Server** permission can change my settings here."


class ModelSwitchSelect(discord.ui.Select):
    """On each reply: re-answer the last question with another model (and keep that model)."""

    def __init__(self, conv: Conversation | None) -> None:
        options = [
            discord.SelectOption(label=f"Re-answer with {label}", value=mid, emoji=emoji, description=desc[:100])
            for mid, (emoji, label, desc) in MODELS.items()
            if conv is None or mid != conv.model
        ]
        super().__init__(
            placeholder="🔁 Re-answer with another model…", options=options, row=1, custom_id="claude:model"
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ReplyView = self.view
        if not can_change_settings(interaction):
            await interaction.response.send_message(NO_SETTINGS, ephemeral=True)
            return
        conv = await view._ready(interaction)
        if conv is None:
            return
        conv.model = self.values[0]
        conv.save()
        await view._answer(interaction, None, conv=conv)


class ReplyView(discord.ui.View):
    """Buttons on the newest reply. Registered at startup too, so they keep working after a restart."""

    def __init__(self, conv: Conversation | None = None) -> None:
        super().__init__(timeout=None)
        self.conv = conv  # None = look the conversation up from the channel
        self.add_item(ModelSwitchSelect(conv))

    async def _ready(self, interaction: discord.Interaction) -> Conversation | None:
        conv = self.conv or get_conv(interaction.channel_id)
        if conv.lock.locked():
            await interaction.response.send_message("⏳ I'm still answering, one sec…", ephemeral=True)
            return None
        if interaction.message is None or interaction.message.id not in conv.last_message_ids:
            await interaction.response.send_message("These buttons belong to an older reply.", ephemeral=True)
            return None
        return conv

    async def _answer(
        self, interaction: discord.Interaction, user_text: str | None, conv: Conversation | None = None
    ) -> None:
        conv = conv or await self._ready(interaction)
        if conv is None:
            return
        await interaction.response.defer()
        async with conv.lock:
            if user_text is None:  # regenerate: drop the last answer, re-ask
                if conv.history and conv.history[-1]["role"] == "assistant":
                    conv.history.pop()
                if not conv.history:
                    await interaction.followup.send("Nothing to regenerate.", ephemeral=True)
                    return
            else:
                conv.add_user(interaction.user.display_name, user_text)
            await stream_reply(conv, followup_sender(interaction), interaction.user.id)

    @discord.ui.button(row=0, label="Regenerate", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="claude:regen")
    async def regenerate(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._answer(interaction, None)

    @discord.ui.button(row=0, label="Continue", emoji="➡️", style=discord.ButtonStyle.primary, custom_id="claude:continue")
    async def cont(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._answer(interaction, "Please continue.")

    @discord.ui.button(row=0, label="Shorter", emoji="✂️", style=discord.ButtonStyle.secondary, custom_id="claude:shorter")
    async def shorter(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._answer(interaction, "Please give a much shorter version of your last answer.")

    @discord.ui.button(row=0, label="New chat", emoji="🧹", style=discord.ButtonStyle.secondary, custom_id="claude:new")
    async def new_chat(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        conv = await self._ready(interaction)
        if conv is None:
            return
        conv.start_new_chat(keep_old=True)
        conv.last_view, conv.last_message_ids = None, []
        conv.save()
        await interaction.response.edit_message(view=None)
        await interaction.followup.send(NEW_CHAT_TEXT)

    @discord.ui.button(row=0, label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="claude:delete")
    async def delete(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        conv = self.conv or get_conv(interaction.channel_id)
        allowed = (
            interaction.user.id == conv.last_requester_id
            or interaction.guild is None
            or interaction.permissions.manage_messages
        )
        if not allowed:
            await interaction.response.send_message("Only the person who asked can delete this.", ephemeral=True)
            return
        if await self._ready(interaction) is None:
            return
        await interaction.response.defer()
        # Forget this exchange too.
        if conv.history and conv.history[-1]["role"] == "assistant":
            conv.history.pop()
            if conv.history and conv.history[-1]["role"] == "user":
                conv.history.pop()
        ids = conv.last_message_ids
        conv.last_view, conv.last_message_ids = None, []
        conv.save()
        channel = interaction.channel
        for mid in ids:
            with contextlib.suppress(discord.HTTPException):
                await channel.get_partial_message(mid).delete()


NEW_CHAT_TEXT = "🧹 New chat started! The previous one is saved: use `/chats` to go back to it."


def settings_text(conv: Conversation) -> str:
    e_emoji, e_label, _ = EFFORTS.get(conv.effort, ("", conv.effort, ""))
    m_emoji, m_label, m_desc = MODELS.get(conv.model, ("", conv.model, ""))
    on = lambda flag: "✅ On" if flag else "🚫 Off"  # noqa: E731
    fast = on(conv.fast) if conv.model in FAST_MODELS else "➖ not available for this model"
    return (
        "### ⚙️ Settings for this channel\n"
        f"**Model:** {m_emoji} {m_label} · *{m_desc}*\n"
        f"**Effort:** {e_emoji} {e_label}\n"
        f"**🌐 Web search:** {on(conv.web)} · **🧮 Code:** {on(conv.code)} · **🏎️ Fast mode:** {fast}\n"
        f"**📝 System prompt:** {on(conv.use_system) if conv.use_system else '🚫 Off (raw Claude)'}"
    )


class ModelSelect(discord.ui.Select):
    def __init__(self, conv: Conversation) -> None:
        self.conv = conv
        options = [
            discord.SelectOption(label=label, value=mid, emoji=emoji, description=desc[:100], default=mid == conv.model)
            for mid, (emoji, label, desc) in MODELS.items()
        ]
        super().__init__(placeholder="Choose a model", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        self.conv.model = self.values[0]
        self.conv.save()
        await interaction.response.edit_message(content=settings_text(self.conv), view=SettingsView(self.conv))


class EffortSelect(discord.ui.Select):
    def __init__(self, conv: Conversation) -> None:
        self.conv = conv
        options = [
            discord.SelectOption(label=label, value=eff, emoji=emoji, description=desc, default=eff == conv.effort)
            for eff, (emoji, label, desc) in EFFORTS.items()
        ]
        super().__init__(placeholder="Choose an effort level", options=options, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        self.conv.effort = self.values[0]
        self.conv.save()
        await interaction.response.edit_message(content=settings_text(self.conv), view=SettingsView(self.conv))


class SettingsView(discord.ui.View):
    def __init__(self, conv: Conversation) -> None:
        super().__init__(timeout=300)
        self.add_item(ModelSelect(conv))
        self.add_item(EffortSelect(conv))
        for attr, emoji, label in (
            ("web", "🌐", "Web"),
            ("code", "🧮", "Code"),
            ("fast", "🏎️", "Fast mode"),
            ("use_system", "📝", "System prompt"),
        ):
            self.add_item(SettingToggle(conv, attr, emoji, label))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if can_change_settings(interaction):
            return True
        await interaction.response.send_message(NO_SETTINGS, ephemeral=True)
        return False


class SettingToggle(discord.ui.Button):
    """An on/off button for one channel setting."""

    def __init__(self, conv: Conversation, attr: str, emoji: str, label: str) -> None:
        self.conv, self.attr = conv, attr
        on = getattr(conv, attr)
        disabled = attr == "fast" and conv.model not in FAST_MODELS
        super().__init__(
            label=f"{label}: {'On' if on else 'Off'}",
            emoji=emoji,
            style=discord.ButtonStyle.success if on and not disabled else discord.ButtonStyle.secondary,
            disabled=disabled,
            row=2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        setattr(self.conv, self.attr, not getattr(self.conv, self.attr))
        self.conv.save()
        await interaction.response.edit_message(content=settings_text(self.conv), view=SettingsView(self.conv))


# ── The bot ─────────────────────────────────────────────────────────────────
class AllowlistTree(app_commands.CommandTree):
    """Slash commands only work in allowed servers (and in DMs if ALLOW_DMS)."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if server_allowed(interaction.guild_id):
            return True
        await interaction.response.send_message("🔒 I'm not enabled here.", ephemeral=True)
        return False


class ClaudeBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # privileged: enable it in the Developer Portal
        super().__init__(
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),  # never ping @everyone etc.
            activity=discord.Game("@mention me to chat · /help"),
        )
        self.tree = AllowlistTree(self)

    async def setup_hook(self) -> None:
        self.add_view(ReplyView())  # buttons on replies keep working after a restart
        if ALLOWED_SERVERS:
            # Register the commands per server: changes show up instantly there. Then remove the
            # global copies, so old commands (like /reset) and duplicates disappear.
            for guild_id in ALLOWED_SERVERS:
                guild = discord.Object(id=guild_id)
                self.tree.copy_global_to(guild=guild)
                try:
                    synced = await self.tree.sync(guild=guild)
                    log.info("Slash commands updated in server %s: %s", guild_id, ", ".join(c.name for c in synced))
                except discord.HTTPException as e:
                    log.warning("Could not update slash commands in server %s (is the bot in it?): %s", guild_id, e)
            self.tree.clear_commands(guild=None)
        await self.tree.sync()  # global commands (none when ALLOWED_SERVERS is set)

    async def on_ready(self) -> None:
        log.info("Logged in as %s (default model %s)", self.user, DEFAULT_MODEL)
        if ALLOWED_SERVERS:
            for guild in list(self.guilds):
                if guild.id not in ALLOWED_SERVERS:
                    log.warning("Leaving server not on the allowlist: %s (%s)", guild.name, guild.id)
                    await guild.leave()
        else:
            log.warning("ALLOWED_SERVERS is empty: any server that invites the bot can use it.")

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if ALLOWED_SERVERS and guild.id not in ALLOWED_SERVERS:
            log.warning("Invited to a server not on the allowlist, leaving: %s (%s)", guild.name, guild.id)
            await guild.leave()

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.user is None:
            return
        if not server_allowed(message.guild.id if message.guild else None):
            return
        is_dm = message.guild is None
        mentioned = self.user in message.mentions
        replied_to_me = (
            message.reference is not None
            and isinstance(message.reference.resolved, discord.Message)
            and message.reference.resolved.author == self.user
        )
        if not (is_dm or mentioned or replied_to_me):
            return

        content = message.content
        for mention in (f"<@{self.user.id}>", f"<@!{self.user.id}>"):
            content = content.replace(mention, "")
        content = content.strip()
        if not content:
            await message.reply("👋 Hi! Ask me anything, or try `/help`.", mention_author=False)
            return

        conv = get_conv(message.channel.id)
        queued = conv.lock.locked()
        if queued:  # instant feedback while another answer is still streaming
            with contextlib.suppress(discord.HTTPException):
                await message.add_reaction("⏳")
        async with conv.lock:
            if queued:
                with contextlib.suppress(discord.HTTPException):
                    await message.remove_reaction("⏳", self.user)
            conv.add_user(message.author.display_name, content)

            first = True

            async def send(text: str, view: discord.ui.View | None) -> discord.Message:
                nonlocal first
                kwargs = {"view": view} if view is not None else {}
                if first:
                    first = False
                    return await message.reply(text, mention_author=False, **kwargs)
                return await message.channel.send(text, **kwargs)

            await stream_reply(conv, send, message.author.id)


bot = ClaudeBot()


@bot.tree.command(name="ask", description="Ask Claude a one-off question (no channel memory)")
@app_commands.describe(prompt="What do you want to ask?")
async def ask(interaction: discord.Interaction, prompt: str) -> None:
    channel_conv = get_conv(interaction.channel_id)
    conv = channel_conv.settings_copy()
    conv.add_user(interaction.user.display_name, prompt)
    first = True

    async def send(text: str, view: discord.ui.View | None) -> discord.Message:
        nonlocal first
        kwargs = {"view": view} if view is not None else {}
        if first:
            first = False
            await interaction.response.send_message(f"> {prompt[:300]}\n{text}", **kwargs)
            return await interaction.original_response()
        return await interaction.followup.send(text, wait=True, **kwargs)

    async with conv.lock:
        await stream_reply(conv, send, interaction.user.id)


@bot.tree.command(name="settings", description="Pick the model, effort, web, code and more for this channel")
async def settings(interaction: discord.Interaction) -> None:
    conv = get_conv(interaction.channel_id)
    view = SettingsView(conv) if can_change_settings(interaction) else None
    text = settings_text(conv) + ("" if view else "\n\n" + NO_SETTINGS)
    await interaction.response.send_message(text, view=view or discord.utils.MISSING, ephemeral=True)


@bot.tree.command(name="clear", description="Start a new chat (the old one is saved, see /chats)")
@app_commands.describe(forever="Delete the current chat for good instead of saving it")
async def clear(interaction: discord.Interaction, forever: bool = False) -> None:
    conv = get_conv(interaction.channel_id)
    if conv.lock.locked():
        await interaction.response.send_message("⏳ I'm still answering, try again in a sec.", ephemeral=True)
        return
    if forever and not can_change_settings(interaction):
        await interaction.response.send_message(NO_SETTINGS, ephemeral=True)
        return
    await conv.retire_buttons()
    conv.start_new_chat(keep_old=not forever)
    conv.save()
    text = "🧹 New chat started. The old one was deleted for good." if forever else NEW_CHAT_TEXT
    await interaction.response.send_message(text)


def chat_label(chat: dict) -> tuple[str, str]:
    n = len(chat["history"])
    when = datetime.fromtimestamp(chat.get("updated", chat["created"])).strftime("%b %d, %H:%M")
    extra = " + memory" if chat.get("summary") else ""
    return (chat["title"] or "Untitled chat")[:100], f"{n} messages{extra} · last used {when}"


def chats_text(conv: Conversation) -> str:
    title, desc = chat_label(conv.chat)
    lines = ["### 💬 Chats in this channel", f"**Now:** {title} · *{desc}*"]
    if not conv.archive:
        lines.append("\nNo saved chats yet. `/clear` saves the current chat and starts a new one.")
    else:
        lines.append(f"\n{len(conv.archive)} saved chat(s). Pick one to go back to it.")
    return "\n".join(lines)


class ChatPicker(discord.ui.Select):
    def __init__(self, conv: Conversation, delete: bool) -> None:
        self.conv, self.delete_mode = conv, delete
        options = []
        for chat in conv.archive[:25]:
            label, desc = chat_label(chat)
            options.append(discord.SelectOption(label=label, value=chat["id"], description=desc[:100],
                                                emoji="🗑️" if delete else "💬"))
        super().__init__(
            placeholder="🗑️ Delete a saved chat for good…" if delete else "📂 Go back to a saved chat…",
            options=options,
            row=1 if delete else 0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        conv = self.conv
        if conv.lock.locked():
            await interaction.response.send_message("⏳ I'm still answering, try again in a sec.", ephemeral=True)
            return
        if self.delete_mode:
            if not can_change_settings(interaction):
                await interaction.response.send_message(NO_SETTINGS, ephemeral=True)
                return
            gone = conv.delete_saved(self.values[0])
            conv.save()
            note = f"🗑️ Deleted “{gone['title']}”.\n\n" if gone else ""
            await interaction.response.edit_message(content=note + chats_text(conv), view=ChatsView(conv))
            return
        await conv.retire_buttons()
        chat = conv.switch_to(self.values[0])
        conv.save()
        if chat is None:
            await interaction.response.edit_message(content="That chat no longer exists.", view=None)
            return
        await interaction.response.edit_message(content=chats_text(conv), view=ChatsView(conv))
        await interaction.followup.send(
            f"📂 Switched back to **{chat['title'] or 'Untitled chat'}** ({len(chat['history'])} messages). "
            "The chat before it is saved in `/chats`."
        )


class ChatsView(discord.ui.View):
    def __init__(self, conv: Conversation) -> None:
        super().__init__(timeout=300)
        if conv.archive:
            self.add_item(ChatPicker(conv, delete=False))
            self.add_item(ChatPicker(conv, delete=True))


@bot.tree.command(name="chats", description="Go back to an earlier chat in this channel")
async def chats(interaction: discord.Interaction) -> None:
    conv = get_conv(interaction.channel_id)
    await interaction.response.send_message(chats_text(conv), view=ChatsView(conv), ephemeral=True)


@bot.tree.command(name="compress", description="Compress this chat's older messages into a memory summary")
async def compress(interaction: discord.Interaction) -> None:
    conv = get_conv(interaction.channel_id)
    if conv.lock.locked():
        await interaction.response.send_message("⏳ I'm still answering, try again in a sec.", ephemeral=True)
        return
    await interaction.response.send_message("🗜️ Compressing memory…")
    async with conv.lock:
        before = conv.approx_tokens()
        n = await conv.compress(keep=4)
    if n:
        text = f"🗜️ Compressed {n} older messages into a memory summary (~{before:,} → ~{conv.approx_tokens():,} tokens)."
    else:
        text = "🗜️ Nothing to compress yet (or compressing failed, see the bot window)."
    await interaction.edit_original_response(content=text)


BOT_NOTES = ("🧹", "📂", "🗜️", "📖", "👋", "⚠️", "⏳", "🔒", "✅")  # bot status messages, not answers


def message_to_turn(message: discord.Message) -> dict | None:
    """Turn a channel message into a chat turn for memory, or None to skip it."""
    me = bot.user
    text = message.content or ""
    if message.author == me:
        # Drop the stats/sources lines (they start with "-# ") and the typing cursor.
        lines = [ln for ln in text.splitlines() if not ln.startswith("-# ")]
        text = "\n".join(lines).replace(" ▌", "").strip()
        if not text or text.startswith(BOT_NOTES) or text[0] in MOON:
            return None
        return {"role": "assistant", "content": text}
    if message.author.bot:
        return None
    if me is not None:
        text = text.replace(f"<@{me.id}>", "@" + me.display_name).replace(f"<@!{me.id}>", "@" + me.display_name)
    for a in message.attachments:
        text += f"\n[attachment: {a.filename}]"
    text = text.strip()
    if not text:
        return None
    return {"role": "user", "content": f"[{message.author.display_name}]: {text}"}


@bot.tree.command(name="reread", description="Read every message in this channel back into my memory")
@app_commands.describe(limit="Only the latest N messages (leave empty for the whole channel)")
async def reread(interaction: discord.Interaction, limit: int | None = None) -> None:
    if not can_change_settings(interaction):
        await interaction.response.send_message(NO_SETTINGS, ephemeral=True)
        return
    conv = get_conv(interaction.channel_id)
    if conv.lock.locked():
        await interaction.response.send_message("⏳ I'm still answering, try again in a sec.", ephemeral=True)
        return
    await interaction.response.send_message("📖 Starting to re-read this channel…", ephemeral=True)
    # A normal message (not the slash-command reply, which can only be edited for 15 minutes).
    status = await interaction.channel.send("📖 Reading this channel's messages…")
    last_edit = 0.0

    async def show(text: str, force: bool = False) -> None:
        nonlocal last_edit
        if force or time.monotonic() - last_edit > 1.5:
            last_edit = time.monotonic()
            with contextlib.suppress(discord.HTTPException):
                await status.edit(content=text)

    async with conv.lock:
        turns: list[dict] = []
        count = 0
        try:
            async for message in interaction.channel.history(limit=limit, oldest_first=limit is None):
                if message.id == status.id:
                    continue
                count += 1
                turn = message_to_turn(message)
                if turn:
                    turns.append(turn)
                await show(f"📖 Reading this channel's messages… **{count:,}** so far")
        except discord.Forbidden:
            await show("🔒 I need the **Read Message History** permission in this channel.", force=True)
            return
        if limit is not None:
            turns.reverse()  # history(limit=N) gives newest first

        # Merge a reply that was split over several messages back into one.
        merged: list[dict] = []
        for t in turns:
            if merged and t["role"] == "assistant" and merged[-1]["role"] == "assistant":
                merged[-1]["content"] += "\n" + t["content"]
            else:
                merged.append(t)
        while merged and merged[0]["role"] != "user":
            merged.pop(0)

        await conv.retire_buttons()
        conv.start_new_chat(keep_old=True)  # the chat before this is saved in /chats
        conv.chat["title"] = f"Re-read of #{getattr(interaction.channel, 'name', 'DM')}"
        conv.chat["history"] = merged
        conv.save()
        tokens = conv.approx_tokens()
        await show(f"📖 Read **{count:,}** messages ({len(merged):,} kept, ~{tokens:,} tokens).", force=True)

        if tokens > COMPRESS_AFTER_TOKENS:
            async def progress(done: int, total: int) -> None:
                await show(f"🗜️ Compressing into memory… **{done:,} / {total:,}** messages", force=True)

            await show(f"🗜️ Compressing into memory… **0 / {len(merged) - KEEP_RECENT:,}** messages", force=True)
            await conv.compress(progress=progress)

    await show(
        f"✅ Done! I read **{count:,}** messages and now remember this channel "
        f"(~{conv.approx_tokens():,} tokens of memory). The chat before this is saved in `/chats`.",
        force=True,
    )


@bot.tree.command(name="help", description="How to use the Claude bot")
async def help_command(interaction: discord.Interaction) -> None:
    embed = discord.Embed(
        title="🤖 Claude bot",
        color=0xD97757,
        description=(
            "**Chat:** @mention me, reply to one of my messages, or DM me.\n"
            "I remember everything in each channel, even after a restart. Long chats are compressed "
            "into a memory summary.\n\n"
            "**Buttons on my replies**\n"
            "🔄 Regenerate · ➡️ Continue · ✂️ Shorter · 🧹 New chat · 🗑️ Delete\n"
            "🔁 The menu under a reply re-answers with another model.\n"
            "⏹️ Stop appears while I'm writing.\n\n"
            "**Commands**\n"
            "`/ask` one-off question · `/settings` model, effort, web, code, fast mode, system prompt\n"
            "`/clear` new chat (old one saved) · `/chats` go back to a saved chat · `/compress` compress memory now\n"
            "`/reread` read the whole channel back into memory"
        ),
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise SystemExit("Set DISCORD_TOKEN (see .env.example).")
    bot.run(DISCORD_TOKEN, log_handler=None)
