# TARZ v3 — Project Guide

This guide describes the **current V3 code** in `Main/v3.py` and the desktop app started by `launch-v3-ui.bat`. It is based on the files present in this repository, not on the older V2 description in `README.md`.

> Scope: the `Playground` folder and `Main/v0.py`, `Main/v2.py`, and `Main/tarz.py` are intentionally excluded. The virtual environment, Python caches, and `.git` internals are also not project source and are not catalogued below.

## What TARZ is

TARZ is a Windows desktop assistant. You can chat with it, ask it to retrieve current information, use voice input/output, and ask it to carry out selected actions on your computer or in supported apps. V3 combines an LLM planner, a LangGraph workflow, callable tools, optional memory, and a pywebview chat UI. Some actions are direct API calls; others control the live Windows desktop and therefore depend on the visible UI behaving as expected.

TARZ is a personal, evolving project rather than a hardened product. Read the limitations and safety notes before connecting accounts or allowing actions.

## What it can do in the current V3 code

- Chat naturally and answer live questions using the available read-only tools.
- Look up fresh information with the `research` tool, using Tavily when configured and DuckDuckGo search as a fallback.
- Use system actions such as opening apps, reading the screen, clipboard operations, volume controls, timers, alarms, and media playback controls.
- Read/send Gmail and work with Google Calendar when their OAuth credentials are configured.
- Use dedicated app workflows for Spotify, WhatsApp, Discord, and Telegram. These mostly automate the desktop apps; they are not all official service APIs.
- Manage local files and folders through the dedicated File Manager tools, within its allowed path roots.
- Execute longer desktop tasks through `computer_agent`, which observes Windows UI Automation and uses screen/vision support when needed.
- Schedule one-off or repeating tasks. Risky scheduled actions are approved at scheduling time; the saved approval can allow the action to run later unattended.
- Use speech-to-text, text-to-speech, background wake-word listening, a floating dock, a stop button, and `Ctrl+Shift+Space` in the desktop UI.
- Save selected personal facts/events and retrieve relevant memories and follow-up questions from a local vector database.

### Features that should not be assumed

- **Excel editing is not supported by the active V3 tool list.** `openpyxl` is installed, but V3's dedicated prompt says there is no Excel tool and tells the model not to invent one. The file manager can create/read ordinary files; it is not an Excel workbook editor. The autonomous desktop agent may attempt Excel through GUI automation, with its normal reliability limits.
- NVIDIA models are defined in configuration, but the current `TOOL_CALLING_LLMS` and `CLASSIFY_LLMS` lists do not call `_nv_first(...)`. Therefore, setting `NVIDIA_API_KEY` alone does **not** currently put NVIDIA into those model routes. The nearby configuration comments claim it is first, but the actual route assignments omit it.
- Several old or alternate UI/tool files remain in the repository. Their existence does not mean the V3 launcher uses them.

## How one request flows through V3

```text
Chat UI / terminal / voice
          │
          ▼
guard_in ── reject unsafe input or mask sensitive values
          │
          ▼
retrieval ── fetch relevant local memory and eligible follow-ups
          │
          ▼
orchastration ── deterministic shortcuts, then LLM planning (up to 4 steps)
       ┌──┴─────────┐
       │            │
      chat        execute ── single / dedicated / autonomous tool pool
       │            │
       └──── loops ─┘
          │
          ▼
gaurdrails_output ── hide secrets and filter unsafe output
          │
          ▼
memory_extraction ── save useful memories in background
          │
          ▼
speak_output ── return text; optionally speak it
```

### Main workflow details

1. **Input and guardrails:** `guard_in` checks the request and replaces recognized private values with session placeholders before sending text to models or tools.
2. **Memory retrieval:** `retrieval` builds a small prompt context from important memories and semantically related memories. Due follow-ups are considered for opening/greeting turns.
3. **Planning:** `orchastration` first checks deterministic shortcuts for a few cases, then asks a classification/planning model for a JSON list of routes and tasks. The plan is capped at four steps.
4. **Execution:** ordinary chat uses `PLAIN_LLMS` and read-only tools. Actions use the selected route's tool set and `TOOL_CALLING_LLMS`. A valid direct tool call on a single-step plan can bypass an extra executor model call.
5. **Handoffs:** research output can be passed as data to a later plan step. Each step records whether it succeeded; a failed step stops later steps.
6. **Approval and cancellation:** risky tool calls go through `confirm_action`. The desktop bridge shows the confirmation UI. Cancellation sets a shared event; agents check it between actions/model calls, so a currently blocked network or desktop call may not stop instantaneously.
7. **Output and memory:** output guardrails mask secrets and can reject a risky answer. Useful personal information is extracted and saved asynchronously; routine tool-only tasks are generally skipped.

### Model routing

`config_settings/config.py` declares model configurations for tool calls, classification, plain conversation, screen vision, transcription, speech, and embeddings. `config_settings/llm_gateway.py` owns retries/fallback, API-key selection, cooldowns, and usage tracking. API keys are read from `.env`; the UI does not currently manage provider keys.

The required keys enforced at V3 startup are:

| Variable | Why it is needed |
|---|---|
| `GROQ_API_KEY_1` | Required Groq model provider. |
| `GEMINI_KEY_1` | Required Gemini provider and default speech transcription route. |
| `JINA_API_KEY` | Required Jina embedding provider for memory retrieval/storage. |

Other keys such as OpenRouter, NVIDIA, Tavily, OpenWeather, Cartesia, Gmail/Google OAuth, OpenAI, Anthropic, and LangSmith are optional for their respective features. Exact configuration names and key pools are defined in `config_settings/config.py` and `.env.example`.

**Current NVIDIA caveat:** NVIDIA configs are built, but `_nv_first` is not applied when `TOOL_CALLING_LLMS` or `CLASSIFY_LLMS` is assigned. NVIDIA is not a normal plain-chat provider in this setup, and its current tool/classification routing requires that omission to be fixed before its key can affect those routes.

## Run TARZ on Windows

### 1. Install Python and dependencies

The included setup batch script targets Python 3.11, but its API-key prompt still writes obsolete variable names. For the current V3 configuration, create the environment and install requirements directly:

```powershell
py -3.11 -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Add required keys

Copy `.env.example` to `.env`, then fill in at least one Groq key, one Gemini key, and the Jina key. Never commit `.env` or OAuth tokens/credentials. Optional features need their own keys or Google OAuth setup.

```powershell
Copy-Item .env.example .env
notepad .env
```

The first Gmail or Calendar use may require completing Google's OAuth consent flow. Consult the relevant tool implementation for the exact credential-file expectation.

### 3. Start the desktop app

Run `launch-v3-ui.bat` from the repository root, or:

```powershell
.\venv\Scripts\python.exe Main\v3_ui.py
```

The UI launcher creates the LangGraph instance, starts the scheduler, opens the chat window and floating dock, and connects the web UI to the Python `Api` class. To run the text/terminal interface instead, use:

```powershell
.\venv\Scripts\python.exe Main\v3.py
```

### Speech and dock settings

The desktop app's Speech/Settings page saves speech configuration to `config_settings/voice_settings.json` (ignored by Git). Background listening is optional. The floating dock can be disabled from settings or closed with its X; task requests from the dock are mirrored into the main chat. The UI registers **Ctrl+Shift+Space** as a global stop shortcut. Windows microphone permissions and a working input device are required for STT.

## Tools and capability boundaries

| Tool group | Examples | Notes |
|---|---|---|
| Chat information tools | Real-time data, weather, news, translation, event/email reading, screen reading | Chat only receives a read-oriented subset of the single tools. |
| Single-step tools | Research, timer/alarm, media controls, system actions, Gmail/Calendar reads/writes, scheduling | A direct planner call can reduce an extra LLM turn for supported single-step actions. |
| Dedicated app tools | Spotify, WhatsApp, Discord, Telegram, file manager | These provide app-specific behavior. Many depend on UI Automation, focus, login state, and app version. |
| Autonomous desktop tool | `computer_agent` | A separate agent plans actions, observes the desktop, acts, verifies, and may replan; it has time/action limits. |
| Speech | Gemini/Cartesia STT, Groq/Cartesia/Windows TTS | Available provider choice depends on credentials, installed packages, and device configuration. |
| Memory | Jina embeddings + local Qdrant storage and retrieval | Needs Jina access and a writable local data directory. It is separate from the current chat history. |

Sensitive actions such as sending email/messages, calls, event creation/deletion, and selected file operations are guarded by confirmation logic. An approval should be read carefully because it authorizes the concrete action shown.

## Project file map

Each entry below describes one file in a single line. Runtime databases, credentials, exported logs, generated images, and old UI assets are identified so they are not mistaken for the V3 source of truth.

### Root files

| File | What it does |
|---|---|
| `.env` | Local secret configuration; machine-specific and must never be committed or copied into issue reports. |
| `.env.example` | Safe template listing current provider and optional feature environment variables. |
| `.gitattributes` | Git metadata settings, including how HTML files are classified. |
| `.gitignore` | Excludes virtual environments, secrets, local databases, OAuth data, caches, and generated output from Git. |
| `README.md` | Existing project README; much of its narrative describes older V2 behavior and should not be treated as current V3 documentation. |
| `README2.md` | This current V3 architecture, setup, feature, limitation, and file guide. |
| `requirements.txt` | Python dependency list for LLMs, LangGraph, audio, UI, automation, web research, memory, and Google integrations. |
| `install.bat` | Legacy setup helper; its API-key prompts/variable names are stale for the current V3 `.env` configuration. |
| `launch-v3-ui.bat` | Windows launcher that runs `Main/v3_ui.py` using the project virtual environment when available. |
| `langgraph.json` | LangGraph CLI configuration; currently points at `./playground/cl.py`, so it is stale/out of scope and does not identify the V3 UI graph. |
| `graph.md` | Mermaid documentation of a graph design; verify against `Main/v3.py` before relying on it. |
| `graph.mmd` | Mermaid source for the same documented graph; may not match the current implementation. |
| `h origin main --force` | Accidental-looking text export of Git commit history, not runtime code; it includes contributor metadata and is not needed to run TARZ. |
| `@AutomationLog.txt` | Local automation log/export; not part of the V3 runtime. |

### `Main/`

| File | What it does |
|---|---|
| `Main/v3.py` | **Current assistant core:** defines state, planning, route/tool selection, guardrails, memory, scheduling, CLI loop, and the LangGraph workflow. |
| `Main/v3_ui.py` | pywebview desktop bridge for V3 chat, voice settings, STT/TTS, background listening, dock, approvals, event polling, and cancellation. |
| `Main/ui.py` | Legacy pywebview UI bridge that imports the excluded `Main/tarz.py`; not used by the V3 launcher. |
| `Main/gui.html` | Legacy embedded web UI asset; not the screen loaded by `Main/v3_ui.py`. |
| `Main/orb.py` | Earlier separate pywebview orb window controlled through a text state file. |
| `Main/orb.html` | HTML/CSS for the earlier standalone orb window. |
| `Main/orb_state.txt` | State file for the older orb implementation; not the current V3 dock state store. |

### `Prompts/`

| File | What it does |
|---|---|
| `Prompts/prompt.py` | General assistant instructions used by the model and other prompt builders. |
| `Prompts/tool_prompt.py` | Planner, single-tool, dedicated-tool, and autonomous-agent policies; contains some capability boundaries. |
| `Prompts/behave_prompt.py` | Voice/personality style instructions prepended to the chat prompt. |
| `Prompts/__init__.py` | Marks `Prompts` as an importable Python package. |

### `config_settings/`

| File | What it does |
|---|---|
| `config_settings/config.py` | Declares provider keys, model IDs/options, route pools, required-key checks, and LangChain client construction. |
| `config_settings/llm_gateway.py` | Shared model gateway for key/model rotation, rate-limit cooldowns, fallbacks, usage estimates, client caching, and errors. |
| `config_settings/guardrails.py` | Detects/masks sensitive values, restores placeholders for permitted local use, and provides input/output safety checks. |
| `config_settings/jev_gate.py` | Calls the JEV safety service when output patterns require an additional safety decision. |
| `config_settings/jev.py` | Older tool-category routing/safety logic; not the main V3 planner path. |
| `config_settings/tarz_web_tool.py` | Browser-driving helper with page parsing and web operations; the current V3 main tool list does not directly register these `web_*` methods. |
| `config_settings/testmm.py` | Memory/embedding tuning helper; intended for local development, not normal app startup. |
| `config_settings/__init__.py` | Marks `config_settings` as an importable Python package. |
| `config_settings/voice_settings.json` | Local UI voice/dock preferences; machine-specific runtime configuration and ignored by Git. |
| `config_settings/tarz_memory_qdrant/` | Local Qdrant persistence directory for memory; contains user data and should not be shared casually. |

### `Actions/`

| File | What it does |
|---|---|
| `Actions/execute_action.py` | Implements system/action tools such as clicks, typing, keyboard input, screen reading, app launching, translation, weather, timers, alarms, and volume. |
| `Actions/app_shortcut.py` | Maps common application names/actions to keyboard shortcuts used by system and browser helpers. |
| `Actions/__init__.py` | Marks `Actions` as an importable Python package. |

### `Audio/`

| File | What it does |
|---|---|
| `Audio/stt.py` | Captures microphone audio and transcribes speech through supported cloud STT providers/fallback. |
| `Audio/tts.py` | Converts assistant responses to speech through Groq, Cartesia, or Windows speech. |
| `Audio/wake_word.py` | Detects the configured wake phrase using local audio/VAD/model logic and plays listening/completion sounds. |
| `Audio/orb_overlay.py` | PyQt6 animated orb and native approval popup implementation; the V3 web dock suppresses its duplicate voice capsule while retaining approval prompts. |
| `Audio/ducking.py` | Windows audio ducking helpers intended to prevent Windows from lowering other audio during TARZ use. |
| `Audio/beep.wav` | Short audio effect used by voice/listening behavior. |
| `Audio/end_beep.wav` | End-of-turn audio cue. |
| `Audio/t2.tflite` | TensorFlow Lite model asset used by local wake-word/audio processing. |
| `Audio/__init__.py` | Marks `Audio` as an importable Python package. |
| `Audio/w` | Empty, unexplained file; appears unused. |

### `Memory_and_Retrieval/`

| File | What it does |
|---|---|
| `Memory_and_Retrieval/memory.py` | Extracts, masks, deduplicates, updates, stores, and retrieves long-term memories and follow-up loops in local Qdrant using embeddings. |
| `Memory_and_Retrieval/rag.py` | Selects core/relevant memories and due follow-ups, ranks them, and renders a size-limited prompt context. |
| `Memory_and_Retrieval/__init__.py` | Marks the memory package as importable. |

### `Tools/` core helpers

| File | What it does |
|---|---|
| `Tools/research_tool.py` | Plans web queries, searches Tavily/DDGS, optionally extracts pages, and returns cited answer plus structured research records. |
| `Tools/scheduler.py` | Stores and runs one-time/repeating scheduled jobs in a local SQLite-backed APScheduler job store, with approval at scheduling time for risky actions. |
| `Tools/real_time_data.py` | Fetches current web/time facts for requests that cannot safely be answered from model memory. |
| `Tools/calendar_tool.py` | Google Calendar create/list/delete operations using Google OAuth credentials. |
| `Tools/media_control.py` | Sends Windows media play/pause/next/previous commands to the active media session. |
| `Tools/cancel_state.py` | Shared cancellation event, exception, and checkpoint helper used by the agents. |
| `Tools/tracable_util.py` | Shared LangSmith tracing helper/utility. |
| `Tools/Autonomous_layer/autonomous_agent.py` | Long-running desktop/browser agent: plans actions, reads UIA/screen state, clicks/types, verifies progress, replans, and returns a structured result. |
| `Tools/Autonomous_layer/screen_layer.py` | Windows UI Automation and screen-reading/action layer used by the autonomous desktop agent. |
| `Tools/Autonomous_layer/__init__.py` | Marks the autonomous-agent folder as a Python package. |
| `Tools/web_agent.py` | Separate browser automation implementation; currently not imported as the main V3 autonomous tool. |
| `Tools/weather.py` | Standalone weather helper; V3 currently imports the weather tool from `Actions/execute_action.py` instead. |
| `Tools/news.py` | Standalone news helper; V3 currently uses the corresponding action-layer tool. |
| `Tools/translator.py` | Standalone translation helper; V3 currently uses the action-layer translation tool. |
| `Tools/timer_alarm.py` | Standalone timer/alarm implementation; V3 currently imports timer/alarm tools from `Actions/execute_action.py`. |
| `Tools/memory.py` | Older/duplicate memory helper, separate from the active `Memory_and_Retrieval` package. |
| `Tools/rag.py` | Older/duplicate retrieval helper, separate from active `Memory_and_Retrieval/rag.py`. |
| `Tools/copy_paste.py` | Empty placeholder module; no active implementation. |
| `Tools/tst.py` | Empty placeholder module; no active implementation. |
| `Tools/discord_gui.py` | Empty duplicate/placeholder; V3 uses `Tools/Dedicated_Tools/discord_gui.py`. |
| `Tools/telegram_gui.py` | Empty duplicate/placeholder; V3 uses `Tools/Dedicated_Tools/telegram_gui.py`. |
| `Tools/__init__.py` | Marks `Tools` as an importable Python package. |

### `Tools/Dedicated_Tools/`

| File | What it does |
|---|---|
| `Tools/Dedicated_Tools/file_manager.py` | File/folder listing, search, metadata, text read/write, copy/move/rename/delete, open, zip, and organization tools with path restrictions and confirmation flags. |
| `Tools/Dedicated_Tools/spotify_gui.py` | Uses Windows UI Automation to search/play Spotify tracks or playlists and check playback. |
| `Tools/Dedicated_Tools/whatsapp_gui.py` | Uses WhatsApp Desktop UI automation to find chats, send messages, and place calls. |
| `Tools/Dedicated_Tools/discord_gui.py` | Discord Desktop tools for messages, mute/deafen toggles, and call answer/decline. |
| `Tools/Dedicated_Tools/telegram_gui.py` | Telegram Desktop message workflow; its current implementation is a small keyboard-driven UI automation routine. |
| `Tools/Dedicated_Tools/gmail.py` | Gmail OAuth service plus read/search/send and job-update email tools. |
| `Tools/Dedicated_Tools/browser_gui.py` | Small browser open/search helper; not part of V3's registered dedicated tool list. |
| `Tools/Dedicated_Tools/spotify_api.py` | Empty placeholder; no Spotify API implementation. |
| `Tools/Dedicated_Tools/telgram_api.py` | Empty placeholder (also misspelled); no Telegram API implementation. |
| `Tools/Dedicated_Tools/gmail_credentials.json` | Local Google OAuth client credential file; sensitive and must not be committed or exposed. |
| `Tools/Dedicated_Tools/gmail_token.pickle` | Local Gmail OAuth access/refresh token cache; sensitive and must not be committed or exposed. |

### `Vison/` and `Screen_Postition/`

| File | What it does |
|---|---|
| `Vison/vision.py` | Older screenshot description/verification implementation; current autonomous agent has its own screen/vision workflow. |
| `Vison/__init__.py` | Marks the misspelled `Vison` directory as a Python package. |
| `Screen_Postition/grid_finder.py` | Finds screen grid coordinates/regions for vision-based UI interaction. |
| `Screen_Postition/get_coordinates.py` | Coordinate inspection helper for the screen-positioning utilities. |
| `Screen_Postition/__init__.py` | Marks the misspelled `Screen_Postition` directory as a Python package. |

### `tarz-ui/`

| File | What it does |
|---|---|
| `tarz-ui/dock.html` | Compact floating dock UI with animated orb, task-step caption, progress, text/voice input, send/stop, and close controls. |
| `tarz-ui/index.html` | Simple static links into the chat and speech pages; not the page opened directly by the V3 launcher. |
| `tarz-ui/voice_settings.py` | PySide6 voice settings UI implementation; current V3 desktop settings page is the HTML screen bridged by `v3_ui.py`. |
| `tarz-ui/voice_overlay.py` | PySide6 overlay/dock design implementation; the active V3 app uses the pywebview `dock.html` plus PyQt6 approval popup instead. |
| `tarz-ui/screens/chat.html` | Main V3 chat page with conversation rendering, composer, settings link, voice controls, and event polling. |
| `tarz-ui/screens/voice.html` | Speech settings page for STT/TTS providers, devices, background listening, voice speed/volume, and dock visibility. |
| `tarz-ui/screens/voice-and-mode.html` | Alternate/older speech-mode UI; not loaded by `v3_ui.py`. |
| `tarz-ui/screens/providers-and-keys.html` | Alternate provider/key UI page; API keys are not currently saved by the V3 UI bridge. |
| `tarz-ui/screens/integrations.html` | Alternate integrations settings page; not currently connected to the V3 API bridge. |
| `tarz-ui/canvas-source/Main.dc.html` | Design-source HTML for the main TARZ UI, not the active runtime screen. |
| `tarz-ui/canvas-source/Voice.dc.html` | Design-source HTML for the voice settings UI. |
| `tarz-ui/canvas-source/Providers.dc.html` | Design-source HTML for provider/key settings. |
| `tarz-ui/canvas-source/Integrations.dc.html` | Design-source HTML for integrations settings. |
| `tarz-ui/canvas-source/canvas.json` | Design/canvas metadata for the source UI files. |

### Local state, generated output, and demo assets

| File or directory | What it is |
|---|---|
| `tarz_jobs.db` | Local scheduler database; may contain pending jobs and should be treated as private user state. |
| `tarz_memory_qdrant/` | Active local vector-memory database and metadata; contains personal data and is not source code. |
| `.langgraph_api/` | Local LangGraph API/checkpoint/cache artifacts; generated state, not required project source. |
| `langgraph.png` | Generated graph image written by `build_graph()`; can be regenerated and is not the source of graph behavior. |
| `grid_screen.png` | Screen/grid debug image generated by coordinate/vision tooling. |
| `screen_vision.png` | Screen capture/debug image; may contain private screen content. Do not publish without inspection. |
| `demo/Video_Project2.mp4` | Demo recording asset. |
| `demo/Video_Project2(1).mp4` | Second/duplicate-named demo recording asset. |
| `demo/Video_nnn.mp4` | Demo recording asset. |

## Disadvantages and observations

These points are based on the current code structure and repository contents:

1. **Windows-specific automation:** the UI, keyboard hooks, microphone, screen automation, and many app integrations rely on Windows APIs, WinForms/WebView2, UI Automation, PyAutoGUI, or Windows audio. Portability to macOS/Linux is limited.
2. **Desktop automation can misfire:** app updates, display scaling, focus, latency, login state, dialogs, localization, or layout changes can break a task. The autonomous agent verifies some steps, but verification is not a guarantee.
3. **Cloud and account dependency:** Groq, Gemini, Jina, and sometimes OpenRouter/Tavily/Cartesia are network services. Rate limits, timeouts, invalid keys, model changes, and outages can interrupt planning, memory, research, or voice.
4. **Memory is an LLM extraction, not a perfect database:** the model decides what is important; retrieval thresholds can miss relevant items or include weak matches. It depends on Jina and local Qdrant state and may store sensitive personal information.
5. **Risky scheduled actions have an approval tradeoff:** approval happens when a risky task is scheduled, not when it later executes. A recurring job can continue acting based on that earlier approval until cancelled.
6. **Cancellation has checkpoints:** stop requests are cooperative. A blocked provider call, long-running tool, or OS automation call may continue until it returns to a cancellation check.
7. **Routing and planning still depend on model output:** V3 uses both deterministic shortcuts and an LLM planner. Invalid planner JSON can fall back to a chat route, and a plausible but incorrect plan can choose the wrong tool. It is capped at four plan steps.
8. **Excel support is inconsistent:** `openpyxl` appears in dependencies and older project requests mention an Excel tool, but the active dedicated prompt says there is no Excel tool. Do not rely on workbook creation through the dedicated tool path until code and prompts are reconciled.
10. **Several files are stale or duplicated:** old `Tools/*` wrappers, old UI pages, `Vison`/`Screen_Postition`, `langgraph.json`, `graph.md`, and `install.bat` do not all reflect the active V3 runtime. This makes onboarding and maintenance confusing.
11. **Private runtime files are in the working tree:** `.env`, Gmail OAuth files, local Qdrant data, screenshots, scheduler DB, and a commit-history export exist locally. Their presence is not evidence they belong in a public GitHub commit; inspect the Git index and keep secrets/user data out of commits.
12. **Testing/documentation gaps:** the repository includes helpers and demo artifacts, but no clear current V3 automated test suite or CI workflow appears in the inspected project files. Recent UI changes also require manual testing on Windows/WebView2.

## Notes for a new contributor

- Treat `Main/v3.py` as the source of truth for assistant behavior and `Main/v3_ui.py` as the desktop integration layer.
- When adding a feature, update its actual registered tool list in `Main/v3.py`, its model-facing instructions in `Prompts/tool_prompt.py`, its UI/API bridge if it needs user interaction, `.env.example` if it needs a key, and this guide.
- Keep credentials, screenshots, local memory, scheduler state, and personal logs out of commits.
- Before claiming a feature works, trace it from the user request through planner route, tool registration, implementation, and result handling; a UI mockup or a dependency alone does not make it active.
