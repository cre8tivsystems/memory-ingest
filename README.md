# memory-ingest

Turn your AI chat history into long-term memory that every assistant you use can share.

`memory-ingest` reads exports from Claude, ChatGPT and Claude Code, uses an LLM **you choose**
(local or hosted) to pull out the durable facts, decisions and preferences, lets you **review
them**, and then writes the approved ones to a memory server such as
[mcp-memory-service](https://github.com/doobidoo/mcp-memory-service). Any MCP client
(Claude Desktop, Claude Code, ChatGPT, Open WebUI, Codex...) connected to that server can then
use them.

```
export folder ──► source adapter ──► LLM extraction ──► review queue ──► memory server
 (Claude,          (conversations,     (your model,        (approve,        (mcp-memory-service,
  ChatGPT,          saved memories)     chunked, credential  edit, reject)    more to come)
  Claude Code)                          filter)
```

![The review queue](docs/review.png)

> **Status: early (0.3).** Works end to end from the web interface or the command line.
> See the [roadmap](#roadmap).

## Why

- **Bring your own model.** Any OpenAI-compatible endpoint: Ollama, LM Studio, vLLM,
  llama.cpp, OpenAI, OpenRouter. Your conversations can stay on your own hardware.
- **Nothing is written until you approve it.** Extraction fills a review queue; you approve,
  edit or reject before anything reaches your memory store.
- **Safe to re-run.** Progress is saved after every conversation. Interrupt it, change
  models, add a newer export: finished work is skipped and failures are retried.
- **Duplicate-aware.** Before writing, each memory is checked against what the store already
  holds.
- **Credentials stay out.** Anything that looks like an API key, token, password or card
  number is dropped, whatever the model returns.

## Supported sources

| Source | What to point it at | Notes |
|---|---|---|
| Claude.ai export | the unzipped export folder | Conversations, plus Claude's saved memory, which is imported directly with no LLM. Claude Code in the cloud too: channel days in which you wrote or answered something, session text, and the channel's memory |
| ChatGPT export | the unzipped folder or `conversations.json` | Follows the branch you ended on; edited-away branches are ignored |
| Claude Code | `~/.claude/projects` or one project folder | Text you typed and Claude's replies; tool output and subagents are skipped |
| Inbox | sessions your devices send (see below) | Always first in the Run page's list; picked by default only when there is no export |

The format is detected automatically. Adding a source is one small class: see
[`memory_ingest/sources`](memory_ingest/sources).

## Quick start: Docker

```bash
docker run -d --name memory-ingest -p 127.0.0.1:8765:8765 \
  -v memory-ingest:/data \
  -v "$HOME/Downloads/exports:/imports:ro" \
  ghcr.io/cre8tivsystems/memory-ingest:main
```

Open http://localhost:8765, then:

1. **Settings**: point it at your model (any OpenAI-compatible `/v1` URL) and your memory
   server, set whose memories these are, and use **Test connection** on both.
2. **Run**: pick an unzipped export from the import folder, run a sample of 10
   conversations, and read the results.
3. **Review**: approve, edit or reject, one at a time or everything matching a filter.
4. **Run** again with **Process everything** (stop and resume whenever you like), review,
   then **Load**.

[`docker-compose.example.yml`](docker-compose.example.yml) runs it next to
mcp-memory-service. Inside Docker, reach a model on the host at
`http://host.docker.internal:<port>/v1`.

The interface has no accounts. It is published on `127.0.0.1` only in the examples above, and
it answers only requests addressed to `localhost`, `127.0.0.1` or `[::1]`. To open it under
another name (say `http://nas.lan:8765`), add that name to `MEMORY_INGEST_ALLOWED_HOSTS`, and
also set `MEMORY_INGEST_UI_TOKEN` so the browser asks for it (any user name, the token as
password).

## Quick start: command line

Requires Python 3.11+. The core has no third-party dependencies; `[web]` adds the interface.

```bash
pip install "memory-ingest[web] @ git+https://github.com/cre8tivsystems/memory-ingest"
memory-ingest serve --import-dir ~/Downloads/exports   # the web interface, or:

cp memory-ingest.example.toml memory-ingest.toml    # then edit
export LLM_API_KEY=...          # if your model server needs one
export MEMORY_API_KEY=...       # your memory server's API key

memory-ingest check                                   # test both connections
memory-ingest extract ~/Downloads/claude-export --limit 10 --subject "Alex"
memory-ingest list                                    # read what it proposed
memory-ingest extract ~/Downloads/claude-export       # the rest (resumes)
memory-ingest approve --all                           # or by id, --tag, --origin
memory-ingest load --dry-run
memory-ingest load
```

On Windows PowerShell, set variables with `$env:LLM_API_KEY = "..."`; they last for that
window only.

## Sessions from several computers

If you use Claude Code on more than one computer, each one can send its sessions to a
single `memory-ingest` server, which extracts memories from them on a schedule. Nothing is
loaded until you approve it in Review.

1. **Add a device.** In Settings → Devices, name the computer and click *Add device*. Copy
   the token it shows: it is shown once. A device token can only upload sessions; it cannot
   open the interface, read memories or change settings. Revoke it there if the computer is
   lost or retired.
2. **Set up each computer** with the push agent (below). From then on each Claude Code
   session is sent when it ends.
3. **Turn on the schedule.** In Settings → Schedule, pick a time. Each day after that time
   the server extracts memories from new sessions. Sessions active in the last hour (you can
   change this) are left for the next run, since they may still be going.

A session that continues after it was processed is not extracted again from the start: only
the new messages are sent to the model, with the two before them for context.

### The push agent

On each computer (Python 3.11 or later; [pipx](https://pipx.pypa.io) keeps it in its own
environment):

```sh
pipx install "git+https://github.com/cre8tivsystems/memory-ingest"
memory-ingest agent setup --url http://192.168.1.20:8765 --token mi_...
memory-ingest push --all        # once: the sessions already on this computer
```

`agent setup` checks the address and token with the server, saves them, and adds a
`SessionEnd` hook to `~/.claude/settings.json` (your other settings and hooks are kept, and
the old file is copied to `settings.json.memory-ingest.bak`). When a session ends, the hook
starts `memory-ingest push` in the background and returns at once, so closing Claude Code
never waits on the network.

Each push sends every session changed since the last one, so a session whose hook never ran
(a crash, a closed terminal) goes with the next. What leaves the computer is the text of your
messages and Claude's replies, with anything that looks like a credential (API keys, tokens,
passwords in URLs, private keys, card numbers) replaced by `[redacted]`; tool calls, tool
output and file contents never do. If the server cannot be reached, uploads wait in a queue
and go first next time.

| Command | |
|---|---|
| `memory-ingest push` | send what changed since the last push |
| `memory-ingest push --all` | look at every session; ones already sent are skipped |
| `memory-ingest push --dry-run` | list what would be sent |
| `memory-ingest agent status` | settings, hook, queue, last push, and whether the server answers |
| `memory-ingest agent uninstall` | remove the hook |

Settings are in `agent.toml` in the agent folder: `%APPDATA%\memory-ingest` on Windows,
`~/Library/Application Support/memory-ingest` on macOS, `~/.config/memory-ingest`
elsewhere (or `MEMORY_INGEST_AGENT_HOME`). The token can come from `MEMORY_INGEST_TOKEN`
instead. To never send a project, add its folder name to `exclude_projects`. For a server
behind Cloudflare Access, add the service token with `--header "CF-Access-Client-Id: ..."`
and `--header "CF-Access-Client-Secret: ..."`. Problems are written to `agent.log` there.
The hook runs the Python it was installed with; after reinstalling, run `agent setup` again.

**Reaching the server.** Uploads skip the host-name check (they carry their own token), so
any address that reaches port 8765 works. At home that is the server's LAN address; publish
the port on the LAN rather than `127.0.0.1` only. Away from home, use a VPN such as
Tailscale or WireGuard, or a tunnel such as Cloudflare Tunnel that exposes only
`/api/ingest/`. Behind Cloudflare Access, give the agent a service token. Claude Code on the
web runs in Anthropic's cloud, so it can only reach a server on the public internet, through
a tunnel, and its environment's network settings must allow that host.

The upload body is `{"conversations": [...]}`, each in the
[`memory-ingest/conversation-v1`](memory_ingest/exchange.py) format, optionally
gzip-compressed (`Content-Encoding: gzip`). Limits per request: 25 MB sent, 200 MB
uncompressed, 500 conversations.

## Comparing models and prompts

Before a long run, check which model or prompt extracts the memories you actually want. In
the web interface, **Compare** runs two to four variants over the same sample of
conversations; each variant changes only what you fill in (model, server, API key,
temperature, memories per call, prompt) and inherits the rest of your settings.

- **Sample**: 1–200 conversations, evenly spread across your history, random (repeatable
  with a seed), the most recent, or the longest. Very short conversations are skipped
  because every variant finds nothing in them.
- **Summary** per variant: memories found, per conversation, **only here** (memories no
  other variant found anything similar to), average length, time, tokens, failures.
- **Side by side**: every sampled conversation with each variant's memories next to the
  others. Mark memories **Keep** or **Drop** to give each variant a keep rate.
- **Use it**: make the winner's settings your defaults, and optionally send its memories
  (minus the ones you dropped) to the review queue so those conversations are not
  extracted again.

Comparison results never reach the memory store unless you adopt them, and a stopped
comparison resumes where it left off. From the command line:

```bash
memory-ingest compare ~/exports/claude --sample 5 \
  --variant label=qwen,model=qwen3-32b \
  --variant label=gemma,model=gemma-3-27b,prompt_file=my-prompt.txt \
  --report comparison.md          # side-by-side Markdown report
```

A variant can also set `base_url`, `temperature` and `max_memories`, and take an API key
from an environment variable with `api_key_env=NAME` (keys never go on the command line).

## Reviewing

`memory-ingest list` shows the queue; `memory-ingest export review.jsonl` writes it to a file
you can read in an editor. Then:

```bash
memory-ingest approve 12 15 40            # specific candidates
memory-ingest approve --tag stylevault    # everything pending with a tag
memory-ingest approve --origin claude-export:memory-file   # all of Claude's saved memory
memory-ingest reject 17 22
memory-ingest approve --all --from-status failed            # retry failed loads
```

Each memory carries tags for its topic, its source and its month (`date:2025-06`), plus
metadata pointing back to the conversation it came from.

## Configuration

Settings come from `memory-ingest.toml` (see
[`memory-ingest.example.toml`](memory-ingest.example.toml)), overridden by environment
variables, overridden by command-line flags.

| Environment variable | Setting |
|---|---|
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | the extraction model |
| `MEMORY_URL`, `MEMORY_API_KEY` (or `MCP_MEMORY_API_KEY`) | the memory server |
| `MEMORY_INGEST_SUBJECT` | whose memories these are, used in the prompt |
| `MEMORY_INGEST_DB` | the local state database (default `./memory-ingest.db`) |
| `MEMORY_INGEST_IMPORT_DIR` | web interface: the folder whose exports can be picked |
| `MEMORY_INGEST_UI_TOKEN` | web interface: require this token (HTTP Basic password) |
| `MEMORY_INGEST_ALLOWED_HOSTS` | web interface: extra host names it may be reached by, comma-separated (localhost always works) |
| `MEMORY_INGEST_INBOX` | where uploaded sessions are kept (default: an `inbox` folder next to the database) |

In the web interface, settings saved on the Settings page are stored in the state database.
A setting given by an environment variable always wins and shows as locked.

### Choosing a model

Extraction is a judgment task: what is worth keeping, stated so it stands alone. Instruction
following and reliable JSON matter more than context length; long conversations are split
into chunks of about 12k tokens. Dense models in the 24–32B range do well on a 24–32 GB GPU.
Try two models on the same `--limit 10` run (use a separate `--db` for each) and compare.

To change what gets extracted, copy the prompt from
[`pipeline/prompts.py`](memory_ingest/pipeline/prompts.py) to a file, edit it, and set
`extraction.prompt_file`. It may use `{subject}` and `{max_memories}`.

## Privacy

`memory-ingest` sends conversation text to the LLM you configure and approved memories to the
memory server you configure: nothing else, and no telemetry. Sessions uploaded by your
devices are stored in the inbox folder until you delete them. The push agent sends text only,
with credentials redacted (see above), and only to the server you set it up with. Its state database holds the
proposed memories and any API keys saved from the Settings page, so keep it somewhere private
(in Docker it lives in the `/data` volume; `.gitignore` excludes it). Prefer environment
variables for keys if you'd rather not store them.

The web interface only reads exports inside its import folder (links pointing outside it are
ignored), never shows saved API keys, refuses requests addressed to host names it does not
know (which blocks DNS-rebinding attacks from web pages), and refuses changes that do not
come from its own page.

## Roadmap

- [x] Pipeline and CLI: Claude, ChatGPT and Claude Code sources; mcp-memory-service destination
- [x] Web interface: settings with connection tests, sample and full runs with live
      progress, a review queue, import
- [x] Docker image (`ghcr.io/cre8tivsystems/memory-ingest`) and compose example
- [x] Side-by-side model and prompt comparison
- [x] Server side of continuous ingestion: device tokens, upload endpoint, inbox, daily
      schedule, extraction of only the new part of a continued session
- [x] Push agent: `memory-ingest push` from a Claude Code hook, with an offline queue
- [x] Claude Code in the cloud, from the Claude.ai export
- [ ] More destinations: Mem0, Basic Memory, plain Markdown / Obsidian

## Development

`dev.py` is the project's task runner, like `npm run`. It uses only the standard library,
so it works on a fresh clone with nothing installed but Python 3.11+, and behaves the same
on Windows, macOS and Linux (on Windows, use `py` if `python` is not found):

```bash
python dev.py dev      # web interface on http://localhost:8765, reloads as you edit
python dev.py test     # run the tests; extra arguments go to pytest, e.g. -k web
python dev.py check    # lint + tests, exactly what CI runs
```

| Task | What it does |
|---|---|
| `setup` | creates `.venv` and installs the project with its web and dev extras (re-run automatically when `pyproject.toml` changes) |
| `dev` / `serve` | the web interface, with or without auto-reload; exports are read from `./imports` unless you pass `--import-dir` |
| `test`, `lint`, `fix`, `check` | pytest, ruff, ruff with fixes, both together |
| `build` | wheel and source package in `dist/` |
| `docker` | build the image and run it on http://localhost:8765 |
| `cli ...` | any `memory-ingest` command inside the environment, e.g. `python dev.py cli list` |
| `clean` | delete build output and caches; `clean --all` also deletes `.venv` |

You never need to activate the virtual environment: every task uses it directly. Tests run
against small synthetic exports in `tests/fixtures`; never commit real exports. The
`imports/` folder and `memory-ingest.db` are ignored by git for the same reason.

## License

[MIT](LICENSE)
