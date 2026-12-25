# Claude Discord bot

An interactive Discord bot that chats using the Claude API (`claude-opus-5-5` by default).

## Features
- **Live data:** it can search the web, read web pages and run code (math, data) to answer questions about news,
  prices, scores, weather and so on. All of this runs on Anthropic's servers, not your computer. The status shows
  🔎 Searching the web / 📄 Reading a page / 🧮 Running code while it works, and sources are listed under the answer.
- **Live replies:** the answer appears word by word as Claude writes it, with a ▌ cursor.
- **Thinking animation:** while Claude thinks you see a spinning moon 🌑🌒🌓🌔, a timer and a live one-line
  summary of what it's thinking about.
- **⏹️ Stop button** while it writes.
- **Buttons on every reply:** 🔄 Regenerate · ➡️ Continue · ✂️ Shorter · 🧹 New chat · 🗑️ Delete.
  Only the newest reply keeps its buttons. Only the person who asked, or a moderator, can delete a reply.
- **`/settings`** (per channel): pick any of 6 models (👑 Fable 5.2, 💎 Opus 5.5, 🔷 Opus 5, 🎵 Sonnet 5.5,
  🎶 Sonnet 5, 🍃 Haiku 5.5), any of 5 effort levels (⚡ low, ⚖️ medium, 🧠 high, 🔬 xhigh, 🚀 max), and on/off buttons
  for 🌐 web search, 🧮 code, 🏎️ fast mode (Opus 5.5 and Fable 5.2 only) and 📝 the system prompt. In servers, only
  people with **Manage Server** can change settings, unless `SETTINGS_ANYONE=1`.
- **🔁 Re-answer with another model:** a menu under each reply. Pick a model and it answers the same question again
  with that model, which stays selected for the channel.
- **Server allowlist:** with `ALLOWED_SERVERS` set, the bot only works in those servers and leaves any other server
  it's invited to. `ALLOW_DMS=0` turns DMs off.
- **Stats line** under each answer: the model, how long it thought, and the total time.
- If you write while it's still answering, your message gets a ⏳ reaction and is answered next.
- Long answers continue in extra messages, and code blocks stay intact across the split.
- Chat by **@mentioning** the bot, **replying** to it, or by **DM**.
- **Permanent memory:** each channel's chat and settings are saved in the `memory` folder next to `bot.py`, so the bot
  remembers everything after a restart, and the buttons on its last reply keep working.
- **Compression instead of forgetting:** when a chat gets long (about 60,000 tokens), older messages are compressed
  into a memory summary that keeps names, facts and decisions, and the latest 10 messages stay word for word.
  `/compress` does it right away.
- **`/clear`** starts a new chat. The old one is saved, and **`/chats`** lets you go back to it, or delete saved chats.
  `/clear forever:True` deletes the current chat instead of saving it.
- **`/reread`** reads every message in the channel (from everyone, plus its own replies) back into memory, then
  compresses it. Use `/reread limit:500` for only the latest 500. Only people with Manage Server can run it, because
  a big channel costs tokens to compress. The chat before it is saved in `/chats`.
- Commands: `/ask` (one-off question), `/settings`, `/clear`, `/chats`, `/compress`, `/reread`, `/help`.
- Never pings `@everyone`, roles or users.

## Setup

### 1. Create the Discord bot
1. Go to <https://discord.com/developers/applications> and click **New Application**.
2. Open **Bot**, click **Reset Token** and copy the token. This is your `DISCORD_TOKEN`.
3. On the same page, turn on **Message Content Intent**. Without it the bot can't read messages.
4. Open **OAuth2 → URL Generator**. Tick the `bot` and `applications.commands` scopes, then the bot permissions
   *Send Messages*, *Read Message History*, *View Channels* and *Add Reactions*. Open the generated URL to invite the
   bot to your server.

### 2. Claude credentials
Run `ant auth login` once (browser sign-in, no key to copy), **or** create an API key at
<https://platform.claude.com> and put it in `ANTHROPIC_API_KEY`.

### 3. Install and run (Python 3.10+)
```bash
git clone https://github.com/Aarymanv/claude-discord-bot.git
cd claude-discord-bot
pip install -r requirements.txt
cp .env.example .env      # then put your DISCORD_TOKEN (and ANTHROPIC_API_KEY, if you use one) in .env
python bot.py
```
Slash commands can take a few minutes to show up the first time.

## Making it faster
The answer starts appearing as soon as Claude writes its first word. The wait before that is Claude thinking.
- **Speed setting:** ⚡ Fast (`low` effort) is the default and the quickest. 🧠 Deep thinks longer.
- **Model:** Haiku 5.5 is the fastest and cheapest, Sonnet 5.5 sits in the middle, Opus 5.5 is the smartest.
  Switch any time with `/settings`.
- **Fast mode** (`CLAUDE_FAST_MODE=1`): Opus 5.5 writes up to 2.5× faster, at twice the price.
- The live message updates about once a second (`EDIT_INTERVAL_SECONDS`). Discord rate-limits message edits, so
  going much below 1 second can make updates stutter.

## Settings (`.env`)
| variable | default | meaning |
|---|---|---|
| `DISCORD_TOKEN` | required | the bot token |
| `ANTHROPIC_API_KEY` | none | not needed if you used `ant auth login` |
| `CLAUDE_MODEL` | `claude-opus-5-5` | default model; `/settings` changes it per channel |
| `CLAUDE_EFFORT` | `low` | default effort: `low`, `medium`, `high`, `xhigh` or `max` |
| `CLAUDE_FAST_MODE` | `0` | `1` turns fast mode on by default (Opus 5.5 and Fable 5.2) |
| `COMPRESS_AFTER_TOKENS` | `60000` | compress older messages once a chat is about this long |
| `KEEP_RECENT_MESSAGES` | `10` | messages kept word for word after compressing |
| `MAX_SAVED_CHATS` | `0` (no limit) | saved chats per channel for `/chats`; above 0, the oldest are dropped |
| `MEMORY_DIR` | `memory` next to bot.py | where chats are saved |
| `EDIT_INTERVAL_SECONDS` | `1.0` | how often the live message updates |
| `WEB_TOOLS` | `1` | `0` turns off web search and web fetch |
| `CODE_EXECUTION` | `1` | `0` turns off the code sandbox |
| `ALLOWED_SERVERS` | empty (all) | comma-separated server IDs the bot works in; it leaves any other server |
| `ALLOW_DMS` | `1` | `0` ignores DMs |
| `SETTINGS_ANYONE` | `0` | `1` lets anyone change `/settings` and switch models, not just Manage Server |
| `SYSTEM_PROMPT` | friendly assistant | the bot's personality and instructions |
| `USE_SYSTEM_PROMPT` | `1` | `0` sends no system prompt at all (raw Claude). `/settings` has an on/off button per channel |

## Notes
- **Refusals:** on Opus and Sonnet the bot asks the API for a server-side fallback. If Claude's safety classifier
  declines a message, the API retries it on a fallback model. If that one declines too, the bot replies
  "Sorry, I can't help with that one."
- **Cost:** every reply resends the chat (memory summary plus recent messages). Prompt caching is on, so the repeated part is billed at
  a much lower rate. Haiku, a lower `COMPRESS_AFTER_TOKENS`, `/compress` or `/clear` all lower the cost.
- **No search limits:** like normal Claude, it searches and reads as many pages as it needs. Web search costs $10
  per 1,000 searches on top of normal tokens. Code execution comes with some
  free sandbox time each month, then is billed per hour. If an organization admin has turned web search off in the
  Claude Console, questions that need it return an API error: turn it back on there, or set `WEB_TOOLS=0`.
- Saved chats are plain files in the `memory` folder. Anyone with access to that PC can read them, and deleting the
  folder wipes all memory. Git ignores the folder, so it is never uploaded.
- Keep `.env` private. It is git-ignored.

## Finding your server ID
In Discord, open **User Settings → Advanced** and turn on **Developer Mode**. Then right-click (or long-press) your
server's icon and choose **Copy Server ID**. Put it in `.env`, e.g. `ALLOWED_SERVERS=123456789012345678`, and add more
IDs separated by commas.
