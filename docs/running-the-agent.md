# Running the agent

This is the container side: the image, the settings, speech, ports, connecting Claude, updating and backups. The Asterisk side is in [asterisk-freepbx.md](asterisk-freepbx.md).

## The image

CI builds `ghcr.io/darek-margas/ai-on-the-line` for every push to `main` (`latest`) and for every release. Releases are tagged by date, `yyyy.mm.dd`, with `.2`, `.3` and so on for further releases the same day, e.g. `2026.12.07`. Tags from November 2026 used a sequence number in place of the day. Pin a release tag in `docker-compose.yml` if you don't want calls to change behaviour after a pull:

```yaml
    image: ghcr.io/darek-margas/ai-on-the-line:2026.12.07
```

To build from your own checkout instead, uncomment `build: .` in the compose file and run `docker compose up -d --build`. The container runs as uid 10001 and writes only to `./data`. Create that folder before the first start, or Docker creates it owned by root and the agent stops with "Can't write to /data":

```bash
mkdir -p data && sudo chown 10001 data
```

## Settings

Everything is in `.env`; [.env.example](../.env.example) lists every setting with a comment. The ones that matter first:

- `OWNER_NAME`, `OWNER_PRONOUNS`: who the agent speaks for. It always introduces itself as that person's assistant.
- `AGENT_NAME`: Jenny by default, after the default voice. The agent gives it only when someone asks its name; the introduction stays "I'm Alex's assistant". Asked whether it's an AI, it still says so. Leave it empty and it answers the name question with "I'm Alex's assistant".
- `SCREENER_RECORDING_NOTICE`: on by default. The screener's greeting tells callers the call is recorded, which many places require.
- `OWNER_BIO`: optional. What the call screener may say about you. Leave it empty and it won't make small talk about you.
- `TIMEZONE` and `CALL_HOURS`: outside numbers are only called within these hours, in this timezone. Write the hours as `08:30-18:30`. A window that ends before it starts, like `22:00-02:00`, runs past midnight. The agent won't start with hours it can't read. A single call can override the hours; extensions are always allowed.
- `ARI_*`, `AMI_*`, `AUDIOSOCKET_ADVERTISE`, `DIAL_ENDPOINT`: the Asterisk connection, see the FreePBX guide.
- `DIAL_*`: which numbers may be dialled, see [dialling.md](dialling.md).
- `API_TOKEN`: required. `openssl rand -hex 32` makes one.
- `APPROVAL_TOKEN`: recommended. A second secret, for approving calls in the browser; Claude never gets it. With it set, calls to numbers you haven't approved before wait on their page until you approve them (`CALL_APPROVAL`, see [Approving calls](#approving-calls)).

Secrets can go in `secrets.env` next to `.env` (`API_TOKEN`, `APPROVAL_TOKEN`, `ANTHROPIC_API_KEY`, `ARI_PASSWORD`). The compose file reads it if it exists, so `.env` can be shared or kept in git without them.

## Speech

Whisper (speech to text) and Piper (text to speech) are separate containers speaking the Wyoming protocol, the same ones Home Assistant uses.

My setup splits them by what they need. The agent and its own Piper run together on a small VM: Piper on a CPU renders a sentence in 100 to 400 ms, which is fast enough. Whisper is the expensive half, so it runs on a NAS with an NVIDIA GPU (`linuxserver/faster-whisper:gpu`, CUDA). That same Whisper serves Home Assistant's voice assistant, and the GPU is shared with Frigate too. The agent only needs `WYOMING_STT` pointing at it. A separate Whisper just for calls would sit idle most of the day while holding a few GB of GPU memory.

Whisper speed decides how fast the agent can answer, and on a phone line its accuracy is tested hardest by short answers: "Eight.", "Yes, it does.", a price. There's little context, and the 8 kHz line cuts off the top half of the voice. I compared models with [`tools/stt_bench.py`](../tools/stt_bench.py). It renders short answers with Piper, squeezes them through phone bandwidth and counts what Whisper gets exactly right. `small`, `medium.en` and `large-v3-turbo` came out about even. `distil-large-v3` was clearly worst on single words, even though it's often recommended as the fast option. I kept `large-v3-turbo`, which on the GPU takes about 300 to 400 ms per line. A run today got 9 of the 11 answers right at a median of 303 ms. The two misses were single digits, "Eight" heard as "Ace" and "Two" as "Choo", which is why numbers that matter are worth having read back on a call.

On a CPU a smaller model (`small.en`, `base.en`) keeps up, but expect more misheard names, numbers and one-word answers. Run the benchmark against your own Whisper before deciding:

```bash
docker compose exec -T phone-agent python - < tools/stt_bench.py
```

`check_setup` also times a round trip, so try it before calling anyone.

The compose file brings its own Piper with the Jenny voice, pinned to one image version, so calls don't start sounding different after an update. It's slowed down a little (`PIPER_LENGTH_SCALE=1.12`), which is easier to follow on a phone line. You can point `WYOMING_TTS` at Home Assistant's Piper instead, but then the agent speaks at whatever speed Home Assistant uses. With a different voice, set `CREDIT_VOICE` to it, or leave it empty.

Names Piper says wrongly can be respelled: `TTS_PRONOUNCE=Siobhan=Shivawn,Nguyen=Win`.

A shared Whisper can go cold. Mine answers in about 300 ms, but after most of a day without use the next line took 8 seconds, and I couldn't see why from the agent's side: an hour idle, a new client and a change of language all left it fast. Outgoing calls wait for a warm-up before they dial. An incoming call only has the length of the greeting, so the caller's first answer waits. `STT_KEEP_WARM_SECONDS=600` has the agent transcribe half a second of silence every ten minutes while no call is on. It logs a warning when that takes more than 2 seconds, which means the interval is too long or the cause is something a ping doesn't fix. Off by default.

A speech server that stops answering doesn't hold a call. Before dialling, Whisper and Piper each get 30 seconds, because a cold Whisper can take 20. During a call, recognition gets 12 seconds and speech 10. Past that the agent says its pre-rendered goodbye, the one it uses when the model fails, and ends the call as `technical_failure`. The goodbye was rendered before the call, so it plays even with Piper gone.

## The model

`DIALOG_LLM=claude:<model>` needs `ANTHROPIC_API_KEY`. Haiku is the default and is quick. I run Sonnet with its thinking set to answer straight away, which follows the conversation better for about the same delay.

`DIALOG_LLM=ollama:<model>` uses a local model through `OLLAMA_URL`. Replies stream either way. A smaller model is fast enough but follows the conversation less well. With gemma4 e4b I saw it ask a question that had just been answered.

`INBOUND_DIALOG_LLM` gives incoming calls their own model, in the same format. Outgoing calls are the hard ones: menus, hold queues, someone who answers a different question. The screener only asks one follow-up at a time and never commits to anything, so a cheaper or local model does the job. I run Sonnet outbound and Haiku on the screener. Left empty, incoming calls use `DIALOG_LLM`. `check_setup` tests both models.

The model has to be in memory before a call. Loading one from disk takes from several seconds to minutes, and a caller won't wait that long. So:

- The agent asks Ollama which models are loaded (`/api/ps`) when the container starts, and loads its model if it isn't there. If Ollama isn't reachable yet, it tries again every minute.
- Every request sends `OLLAMA_KEEP_ALIVE`, `-1` by default, which keeps the model loaded indefinitely. A shorter value lets Ollama unload it between calls, and the next call starts with a long silence.
- If the same Ollama serves something else, Home Assistant for example, use the model it already runs. Two models kept loaded forever need memory for both. If they don't fit, Ollama swaps them, and whichever is used next waits for the load.

`check_setup` loads the model too and reports how long that took.

When the model fails, the other side shouldn't hear dead air or an API error. An outgoing call warms the model up before dialling, and doesn't dial if that fails: out of credit, Ollama down, or no answer within 5 minutes. During a call each reply gets 10 seconds to start. After the first miss the agent says "Sorry, bear with me a second." and tries once more, for 8 seconds. If that fails too, it says a goodbye that was rendered before the call ("Sorry, I've hit a technical problem on my end and can't carry on the call right now...") and ends the call as `technical_failure`, with the reason in the call's error. An incoming call is answered either way. If the model failed its warm-up during the greeting, the caller's first words get the goodbye straight away.

Claude, on your side of MCP, only writes the brief and reads the result. The model above does the talking.

## Ports

| Port | Who connects | What for |
| --- | --- | --- |
| 8090 | MCP clients, your browser, the PBX (`/inbound`) | MCP, call pages, recordings, incoming-call registration |
| 9092 | The PBX | AudioSocket: call audio both ways |
| 10200 | The agent | Its own Piper (inside the compose network) |
| 10300 | The agent | Whisper, wherever you run it |

The agent connects out to Asterisk on 8088 (ARI and AMI over HTTP) and to Ollama on 11434 if you use it. Everything on 8090 needs the API token. Browsers are asked for it once and get a cookie. Don't expose 8090 or 9092 to the internet.

## Connecting Claude

Claude Code:

```bash
claude mcp add --transport http ai-on-the-line http://<docker-host>:8090/mcp --header "Authorization: Bearer <API_TOKEN>"
```

The Code tab in Claude Desktop uses the same setup. Claude Desktop's chat connectors expect OAuth rather than a fixed token, so for chat, bridge it with `mcp-remote` in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "ai-on-the-line": {
      "command": "npx",
      "args": ["mcp-remote", "http://<docker-host>:8090/mcp", "--allow-http",
               "--header", "Authorization: Bearer <API_TOKEN>"]
    }
  }
}
```

Then ask it to run `check_setup`, and to call the test receptionist on 7999.

The tools are `place_call`, `get_call`, `list_calls`, `cancel_call`, `hang_up`, `get_status` and `check_setup`. Calls take minutes, so the client places a call and then polls `get_call`. The MCP server's own instructions tell it how to write a brief and report back, so a plain request like "ring these three motels and ask about a family room on the 12th" works.

| Tool | What it does |
| --- | --- |
| `place_call` | Queues a call. `run_at` places it later. `retry_times` and `retry_interval_minutes` dial again if it doesn't connect |
| `get_call` | Status, answers, notes and transcript of one call |
| `list_calls` | Recent calls. `status="pending"` gives everything that hasn't ended; `before` pages back |
| `cancel_call` | Drops a call that hasn't been dialled: waiting for approval, its time, its next retry or a free line |
| `hang_up` | Ends a call that is ringing or on the line |
| `get_status` | Calling hours, approval mode, which numbers may be dialled, limits, what is waiting. Tests nothing |
| `check_setup` | Tests Piper, Whisper, the PBX and the model |
| `open_campaign`, `get_campaign`, `list_campaigns`, `add_to_campaign`, `set_campaign_end`, `close_campaign` | Several calls for one purpose, with callbacks matched to them. See [Campaigns and callbacks](campaigns.md) |

`place_call` also takes `transfer_to`, which lets the agent put the callee on hold and ring you when they ask for the account holder or won't talk to an AI. See [Bringing the owner into a call](handover.md).

A call placed with retries stays one call with one ID. Each attempt that didn't connect is listed under `attempts` with the reason the PBX gave, and on the call's page. A call that connects is never retried, voicemail included. Retries stop early when the number isn't in service (hang-up causes 1, 22, 28), when the network refuses twice running with the same cause, or when the next try would fall outside `CALL_HOURS`. A phone that is switched off (cause 20) is tried again.

Every result carries `approval`: `not_needed`, `needed`, `approved` or `rejected`.

`answer_sources` in a call's result maps each answer to transcript lines, counted from 1: what the other side had just said when the agent recorded or changed that answer. It says where to look. It does not say the answer is right, and there is no confidence value: a model's own "high" isn't worth a field.

The tools carry MCP annotations for clients that ask before running one. `get_call`, `list_calls` and `get_status` are read-only. `place_call` is marked as reaching outside, `hang_up` and `cancel_call` as destructive. `check_setup` changes nothing but calls the models, so it costs a little.

I added these after connecting ChatGPT through OpenAI's tunnel on 4 December 2026 and asking it what it missed. It hadn't found that `hang_up` also cancels a waiting call, and it asked for two rules that were already in the server's instructions, so those rules are now also in the descriptions of `place_call` and `get_call`.

A person has to approve each call somewhere, because transcripts carry callers' words into the session that can dial. Either set `APPROVAL_TOKEN` (below), or don't add `place_call` to Claude Code's `permissions.allow` so it asks before every call. With approval in the agent, allowing all five tools is fine, and scheduled or unattended Claude runs can place calls that wait for you. More in [SECURITY.md](../SECURITY.md).

### Approving calls

With `APPROVAL_TOKEN` set, `place_call` still returns at once, but a call to a number that isn't approved yet gets the status `awaiting_approval` and doesn't dial. Claude is told it can't approve it and gives you the link. The call page shows the whole brief, with Approve and Reject buttons: the number and the time, the goal, the opening line, each question, what the agent may tell them, what it must not do, and the context. It also says when a call has a longer time limit than usual, ignores calling hours, or has its hours checked in another timezone. Read the "must not" list like the rest: it goes into the agent's instructions word for word. The call list shows a line for every call waiting.

<img src="images/call-approval.png" alt="A call page waiting for approval: a sales call to a carrier, scheduled for 09:15, showing the opening line, the four questions, what the agent may tell them and the context, with Approve and Reject buttons and a ticked 'Approve this number for later calls too'." width="620">

That's a real one, number blurred. Claude scheduled it for when the sales line opens; the page is everything the agent will say and ask, so this is the place to catch a brief that's wrong or one that came from something a caller said.

Sign in on the page with the approval token instead of the API token; it opens everything the API token does and adds the buttons. **Sign out** in the page header switches back. Claude's API token gets a 403 on approve, also through the web pages, so a session that has the token and a shell can't approve its own calls.

Approving can remember the number (`new_numbers`, the default once the token is set). **Approved** in the page header lists the remembered numbers; signed in with the approval token you can remove one or add a number before any call to it. Extensions and `APPROVED_NUMBERS` never wait. `CALL_APPROVAL=all` asks every time. Nothing approved within `APPROVAL_HOURS` (24) of the call being due is cancelled with outcome `expired`.

`place_call` takes `run_at`, a local time like `2026-11-20 09:30` up to 30 days ahead. The call shows as `scheduled` and dials then; approve it any time before. Calling hours are checked when it's placed and again when it dials. Waiting and scheduled calls survive a restart of the container, and so does a call that was waiting for a free line.

## The web pages

Port 8090 also serves a few pages for people. The first visit asks for the API token and sets a cookie, so the call links in Claude's reports open straight away after that.

The buttons on these pages (approve, reject, delete, the approved-numbers list) only work from the page itself. A form sent with the cookie from any other address is refused, including another service on the same machine. Behind a reverse proxy over plain HTTP, the proxy has to pass the `Host` header through or set `X-Forwarded-Host`, or the agent can't tell its own pages from someone else's and refuses the buttons. Over HTTPS the browser says where a form came from and no proxy setting is needed.

- **`/`**, the call list: every call, newest first, with direction, who, length and result. It refreshes itself.
- **`/calls/<id>`**, one call: the goal, the answers or message, notes and the full transcript. While a call is live, the page refreshes and the transcript grows. A call waiting for approval shows its brief and, when you're signed in with the approval token, Approve and Reject. A scheduled call, one waiting for its time or for its next retry, shows its brief and a Cancel the call button. A call that is dialling or on the line has Hang up instead. Both ask first, and with `APPROVAL_TOKEN` set only that token sees them. A call that has ended has a Delete call button at the bottom, which asks first and removes the call from the list for good: transcript, answers and notes. The PBX's own recording isn't touched. With `APPROVAL_TOKEN` set, only that token sees the button.
- **`/test`**, a form for trying the agent without Claude: a number or extension, an opening line and one question per line. Extensions can be called any time; outside numbers only within calling hours. Signed in with the approval token, calls from the form count as approved.

With the PBX recordings mounted (`RECORDINGS_DIR`), the agent levels each call's two sides when it ends and mixes them again, so neither voice is much louder than the other. [Recordings and levelling](recordings.md) says how, where the result is kept, and the settings (`LEVELLER`, `LEVELLED_KEEP_DAYS`).

A call page then has a player and one Download line under it:

- **recording with credit**: the call as a WAV, with "Made with AI on the Line" in its metadata and, unless `EXPORT_SPOKEN_CREDIT=false`, a short spoken credit at the start. The stored recording isn't changed. The line under it is the credit to paste if you publish the recording.
- **test sample, transcript only**: the redacted transcript with timings, no audio. This is the one to share, after reading it.
- **test sample, with original audio**: the same plus each side's recording. Keep it to yourself.

Without the recordings there's no player, and the only download is a test sample with the transcript and timings. [test-samples.md](test-samples.md) explains samples and how to contribute one.

## Email reports

A screened call is easy to miss until you open the call list. With `SMTP_HOST` and `EMAIL_TO` set in `.env`, the agent emails a report when a call ends. The subject says who called and why ("Call from Sam (Riverside Nursery): returning a call about trees"). The body has the call page link, answers, notes and the full transcript.

With `RECORDINGS_DIR` set, the recording is attached as a WAV once it has been levelled, which can take a minute after the call ends. It's about 1 MB a minute, and recordings over `EMAIL_MAX_MB` (default 15) get a note to play them on the call page instead.

`EMAIL_CALLS=inbound` (the default) covers calls the agent answered. `all` adds outbound call reports. Mail goes out as plain SMTP with no login (`SMTP_PORT`, default 25), meant for a relay on your network. `EMAIL_FROM` defaults to `EMAIL_TO`. A mail failure is logged and never affects the call.

## How a call ends

`get_call` and the call page give every call a status, and a finished call an outcome.

| Status | What happened |
| --- | --- |
| `finished` | Someone, or something, was on the line. The outcome says how it went: `completed`, `declined`, `hung_up`, `time_limit`, `technical_failure` and so on. |
| `not_answered` | It rang out, was busy or the network refused it. A note on the call gives the reason the PBX reported (busy, not in service, rejected, congestion) with its dial status and hang-up cause, or, when the PBX's event stream wasn't connected, how long it took and whether the ring time ran out. |
| `failed` | It never got as far as a conversation, or broke: outside calling hours when it was due, the model unavailable before dialling, a PBX error, the container restarted mid-call. The call's error says which. |
| `cancelled` | Nobody was reached and that was intended: you rejected it, nobody approved it in time (`expired`), or you stopped it with `cancel_call`, `hang_up` or the page before anyone answered. |

Stopping a call that is already talking ends it as `finished` with outcome `hung_up_by_owner`.

A call that was passed on before it was answered has `forwarded` in its result, and a line on its page and in the emailed report. It holds `hops`, the targets the PBX followed (`pbx`), what the far network reported (`network`: the forwarding number, the target and the reason, each only when given) and `answered_as`, the number the carrier asserts for whoever picked up when it isn't the one dialled. `hops` is a minimum, and no `forwarded` doesn't mean nobody forwarded the call: most networks do it without saying so. [The Asterisk guide](asterisk-freepbx.md) says where each part comes from.

When Whisper, Piper or the model fails during a call, the other side hears a short apology before the line closes, and the outcome is `technical_failure`.

Only live calls are kept in memory. A call that has ended is read from the database, so the call list survives restarts and doesn't grow the container's memory.

## Updating

```bash
docker compose pull && docker compose up -d
```

The call database gets new columns on start when a release needs them. Nothing has to be migrated by hand. Read the release notes for changed settings: 2026.11.1.1 needed `DIAL_LOCAL_AREA_CODE` for 8-digit local numbers, 2026.11.2.27 tightened the dialling rules and stops at start-up on a `CALL_HOURS` it can't read, and 2026.12.07 stops at start-up on a yes/no setting that is neither (`BARGE_IN=maybe`) or an `AUDIO_RATE` other than 8000, 16000, 32000 or 48000.

A call in progress is cut off by a restart and marked failed. Check `list_calls` first.

## Backups and personal data

`./data/phone-agent.db` (SQLite) holds every call: numbers, briefs, answers and full transcripts. That's personal data about the people you called and the people who called you. Back it up like any other database, and delete what you don't need. Recordings stay on the PBX.

Logs at `LOG_LEVEL=INFO` have timings only. `DEBUG` also logs what was said on each call, which helps when tuning turn-taking but puts transcripts in your log collector.

## Limits

- `MAX_CONCURRENT_CALLS` (default 1): outgoing calls run one at a time, extra ones queue.
- `MAX_INBOUND_CALLS` (default 1): one screened call at a time. Further callers hear the PBX's fallback.
- `MAX_CALL_SECONDS` and `INBOUND_MAX_SECONDS`: hard limits per call. Time an outgoing call spends on hold isn't counted, so a long queue doesn't cut the conversation short once someone answers. A call that needs longer can ask for up to 120 minutes with `place_call`'s `max_minutes`; it may then also wait that long in a queue.
- `DIAL_HIDE_NUMBER_ENDPOINT`, `DIAL_HIDE_NUMBER_FOR`, `DIAL_HIDE_NUMBER_PREFIX`: calls that withhold your caller ID, per call (`place_call`'s `hide_number`) and by default for call-centre number types. Off until one of the first and last is set. See [Which numbers it dials](dialling.md#hiding-your-number).
- `RECORDING_NOTICE`: on outgoing calls, when their recorded announcement says the call is recorded, the agent answers at once with a pre-rendered "This call is being recorded on our side as well." It's said to their recording only: once a person is on the line it never brings it up, and if they ask whether the call is recorded, it says honestly that it is. `place_call`'s `recording_notice` sets it per call. Leave it off if you don't record calls.
- `MAX_HOLD_SECONDS` (1800): the longest it stays in a hold queue before giving up. It is also the most hold time a call gets back in all: holds beyond that count against the call's own limit. An incoming call gets none back.
- `HOLD_TIMEOUT_SECONDS`: how long a completely silent line is tolerated before it hangs up.

---

Part of [AI on the Line](https://github.com/darek-margas/ai-on-the-line) by Darek Margas. This page is licensed under [CC BY-SA 4.0](LICENSE.md).
