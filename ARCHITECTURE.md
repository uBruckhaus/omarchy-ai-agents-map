# AI Agents Map: architecture for reviewers

This page is a map of the code for anyone reviewing AI Agents Map. It shows where the processes run,
how the modules are layered and which function each risky operation goes through, so a review can
start at those places. The README's **Privacy and capabilities** section is the full list of what
the plugin reads, writes, starts and fetches. This page says **where in the code** that happens.

Names are real module and function names of the commit this file is in. The diagrams come from the
technical manual (UML 2, drawn from a script), so they show structure, not every detail.

## In one paragraph

A Python 3 / GTK 4 app (`ai_popup.py`, class `AgentsMap`) started from the bar through a bash toggle
script. Opening the window only reads files and `/proc`. Nothing is started, installed or sent until
the user clicks. Every change to another program's settings is a `connect.Plan`: it is shown as a diff,
the old files are backed up, the new ones are written atomically, and Undo puts the old ones back. One
optional user service (`provider_watch.py`) starts and stops local LLM servers together with the agents
that use them. There is no root process and no shell: children are argv lists, and the one terminal
command line is shlex-quoted word by word.

## Processes and files

![Processes and files](docs/architecture/processes.png)

- **Bar → toggle.** `BarWidget.qml` only runs `ai-agents-map-toggle`. The script keeps a PID file in
  `$XDG_RUNTIME_DIR` (or a private 0700 fallback). It signals (`SIGUSR1`) a PID only after checking
  uid, interpreter, exact script path and kernel start time. Same checks in Python: `pidfile.py`.
- **App.** `ai_popup.py` holds itself (`Adw.Application.hold`): closing hides the window, the next
  click shows it. Slow work runs on worker threads and comes back with `GLib.idle_add`.
- **Window shell.** Two header tabs (`main_tabs.MainTabs`, a mixin of `AgentsMap`): **Projects**
  (`projects_page.ProjectsPage` over `projects_controller`, the in-process `project_center.ProjectCenter`
  called only from worker threads) and **AI Map** (`map_view.MapView`). Every route away from an open
  project (tab, Ctrl+1/2, a header action, closing) goes through `MainTabs.leave_pages` →
  `projects_prepare_leave` (Save / Discard / Cancel, nothing while a step runs). The links between the tabs
  only navigate: `reveal_on_map` pans and marks a box (`MapView.set_focused`, nothing saved),
  `projects_for_agent` opens the board with an agent chip; the map's refresh raises the center's
  `discovery_generation` so the next project list looks at agents and runtimes again. The project summary
  (tab counts, the map's "Used in N projects") is read on a worker every 10 s while the window shows.
- **Service.** `ai-agents-map-providers.service` exists only while *Settings › Start local LLMs with
  their agents* is on (`provider_watch.ensure_service`). It reads `providers-with-agents.json`
  through `provider_watch.read_config`, which keeps only runtime keys, unit names and ports that pass
  `NAME_RE` / `_entry` (64 KiB cap). The service builds its `systemctl --user` commands itself and
  never takes a command line from the file.

## Layers

![Layers](docs/architecture/layers.png)

Pages (blue) read the model of the PC (green) and build plans in the change layer (orange). Everything
that touches the outside world is in the platform layer at the bottom. **A review can concentrate on
that layer and on the change layer.** The pages above them call into these.

## Where each risky operation goes through

| Operation | Goes through | Notes |
| --- | --- | --- |
| Run a program, read its output | `ai_core.read_bounded_output` | argv list, no shell, byte cap + one deadline; secrets on stdin |
| AI look-ups (`claude -p`, `codex exec`) | `plugin_ai.run_bounded` via `plugin_ai.look_up` / `ai_helper.look_up` | own session, agent-session variables removed (`clean_env`), output capped, answer validated (`smart_check.validate`, `mcp_updates`), never run |
| Anything from the web | `netfetch.fetch` / `fetch_json` | curl, https only (`_check`), redirects counted, headers in curl's config on stdin (`_quote`), size + time caps |
| Downloads (LLM servers, models) | `install_ctl.download`, `install_ctl.sha256_of` | `.part` file opened without following links (named after the checksum: `install_ctl.staging_path`), published SHA-256 checked before unpacking, `MAX_DOWNLOAD` / `MAX_UNPACKED`; models (`models_ctl.download_gguf`) pinned to the repo's commit and Hugging Face's SHA-256 per file (`pinned_parts`), an existing same-named file kept only when it is that file (`_same_bytes`), never replaced (`replace=False` → `install_ctl._place_new`: hard link, or `renameat2(RENAME_NOREPLACE)` where there are no hard links; both fail on an existing name, and where neither works it stops) |
| Move or copy model files (Models page, Reorganize) | `model_move.move_file`, `model_layout._move` → `_copy` | Reorganize reaches each source through `_open_parent` (walked from `/` one folder at a time with `O_NOFOLLOW`, since the plan holds real paths) and it must still be the file the preview recorded (`Step.ident`, device and inode); the source is opened once without following links (`_open_own`, folder entries relative to the folder's descriptor) and must be this account's own regular file or folder; the copy reads only that descriptor into a 0600 `.part`, and the source is removed only if it is still the same file (`_same_file` / `_identity`) |
| Local provider configuration (Configure for this PC, also from Ask AI) | `provider_config.collect` → `preview` → `apply` / `undo` | facts read fresh (hardware, the provider's own files, no links); an Ask AI proposal is only values checked by `provider_config.proposal_answer` against the verified schema and opens the page filled in (`open_provider_config(prefill=…)`); nothing is written before the reviewed preview; backup and Undo; Settings › Rules ("update providers") asked again on apply |
| Change another program's settings | `connect.apply`, `connect.undo` | backup + `manifest.json` (0600) first, atomic write (temp, fsync, rename), owner-only mode kept, new files 0600; Undo leaves a file alone that was changed again since |
| Claude Code's MCP list | `mcp_ctl._claude_json_change` → `connect.apply` | `~/.claude.json` edited as one planned change, refused if Claude wrote it in the meantime; deliberately **not** `claude mcp add-json`, whose argv (keys in env, headers, URL) other accounts could read in `/proc/<pid>/cmdline` |
| Commands in a terminal the user watches | `desktop_omarchy.run_in_terminal` / `run_steps_in_terminal` | every word shlex-quoted; `sudo` only for system-package installs, password typed in that terminal (`install_dialog`) |
| systemd user units | `provider_watch` (`systemctl --user`), `install_ctl` (units it writes) | only units it installed or that start a local LLM; unit paths refuse `%`, quotes, `$`, backslashes, control characters; `install_ctl.Installer.owns`: its unit and settings files start with `owner_line()`, and only those (or a 2.3.7-or-earlier file of the install still there, `legacy_owned`) are replaced, changed or removed, and only their service is stopped (2.3.8) |
| Local LLM APIs on 127.0.0.1 | `netfetch.fetch(local=True)` after `loopback.require_own_listener` | only listeners owned by this user (`/proc/net/tcp` uid column) |
| The local helper (Smart Check, MCP advice, Performance tips, Provider Configuration, Ask AI, reports, Topic summaries; 2.4.0) | `ai_helper.advise` / `reports_ctl.ask_with` / `reports_ctl.classify_entries` → `local_helper.ask` → `plugin_ai.local_http` | no agent program is started; one POST to `http://127.0.0.1:<port>/v1/chat/completions` per question, the URL built from the port number of a detected model server (`local_helper.candidates`), never from a settings file; only ports in `plugin_ai.LOCAL_PORTS` (8080, 11434, 1234); `port_is_trusted(own_only=True)` as a first filter, then `check_peer(own_only=True)` on the connected socket before the first byte (`local_http(…, own_only=True)`: only a model server running under your own account, the socket that accepted this connection belongs to this user's uid, a system service is not enough); plain socket, no proxy, bounded in time and size, never retried; reports and Topic summaries only with the consent keyed on (server kind, port, model) |
| AI Project Center agents (plan, run, team setup) | `project_center.ProjectCenter` → `project_supervisor.run` | argv only from the adapter's `[project]` table (`adapter_data._check_project`: the agent's own command, no `--`, never `{prompt}`); the prompt (below 120 KiB) never in argv: on stdin (`stdin = true`), as one stream-json event for agy (`stdin = "agy-stream-json"`, answer converted by `project_center.agy_text`), or in a private 0600 file `{prompt_file}` / `{prompt_file_instruction}` names (`plugin_ai.write_prompt_file`, deleted after the assignment); a table that would still carry `{prompt}` is left out (`adapter_data.without_argv_prompts`, `Harness.refused`) and never filled in from the built-ins; agent-session variables removed (`agent_environment`); fixed per-phase variables only from the adapter's `[project.env.<plan|run|setup>]` and only audited names with their own values (`adapter_data.PROJECT_ENV_NAMES`: goose's `GOOSE_MODE`; Copilot's `COPILOT_ALLOW_ALL`, `COPILOT_ASSISTED_APPROVAL`, `GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS`/`_REPO_HOOKS`/`_WORKSPACE_MCP` and `COPILOT_AUTO_UPDATE` only as `false`; the user's own deliberate environment such as sign-in commands or telemetry passes through, a variable is turned off only when its user value would let the project itself run code), checked again at every dispatch and part of the plan approval; Settings › Rules asked before every assignment; a subreaper supervisor per assignment holds the project's run lock until its whole tree is gone (pidfd + start time before each signal); output kept to 64 KiB; the store (`ai-project-center/projects.json`, 0600, ≤ 16 MiB, at most 64 projects) is written atomically before any start, and a failed write stops all work |
| Credentials | `agent_status.credentials_present` | checks only whether a credential file **exists**; credential files are never opened |
| Paste into text fields | `text_guard.TextGuard` | `wl-paste`, at most 8 KiB (`ai_core.MAX_PASTE_BYTES`), no drops, no middle-click paste |
| Agent facts | `adapter_data.check` on `adapters/*.toml` | schema of allowed keys and types, 256 KiB per file; shipped with the plugin, nothing loaded from elsewhere |
| Signed add-ons (the plugin's own `addons/`) | `addons.verify_all` → `addons.verify` → `addons.signature_ok`; then `addons.load_all` → `addons.load` | `ssh-keygen -Y verify` through `ai_core.read_bounded_output` against `addons.ALLOWED_SIGNERS`, every file's SHA-256 against the signed `MANIFEST.sha256`; data only (`addons.data_only_refusal`); loaded from the verified bytes kept in memory, never read from disk again. At the start (2.4.1) `verify_all` runs on one worker thread (at most six checks at once) and changes no table; the result is used for the loads of that one start, every later load verifies again |
| MCP registry answers | `mcp_registry` (`MAX_SERVERS`, `MAX_OPTIONS`, `MAX_ARGUMENTS`, `MAX_FIELDS`, `MAX_BYTES`) | budgeted before any form is built |
| Agents' session files (usage statistics box on the map) | `usage_box.Rates` → `tail_lines` | only the folder the agent's adapter names (`[replies]`), its newest `*.jsonl` written in the last minute; opened with `O_NOFOLLOW`, must be this account's own regular file; only its last 256 KiB, lines over 64 KiB skipped; only numbers, times and model names are taken (no message text); folder scan capped at 20,000 entries every 10 s |
| Subagents and agents using agents (map mark, Subagents page, arrows) | `subagents.claude_projects` / `opencode_db`, `subagents.agents_using_agents` | where an agent keeps them comes from its adapter (`[subagents]`); Claude Code: the project folder of each running instance's own working folder (`/proc/<pid>/cwd`, own processes only), session folders and `subagents/` checked with `lstat` (own directories, no links), each `.meta.json` opened with `O_NOFOLLOW`, own regular file, at most 16 KiB, only its type and one-line task taken (plain text, 200 characters); a transcript only for its time, and if written in the last minute its last 256 KiB (`usage_box.tail_lines`) for tool names only; at most 2,000 sessions per folder and 40 subagents; OpenCode's database opened read-only (not through a link), one parameterized query, 40 rows; the process tree: parent ids only (`/proc/<pid>/stat`), at most 12 levels |
| Agents' token counts (API cost card, cost label) | `agent_sessions` readers (`codex-files`, `pi-files`, `dsh-files`, `gemini-files`, `openclaw-db`, `omp-db`, `goose-db`, `crush-db`), `claude_sessions`; `agent_status.costs` with `plugin_costs` | which agent's files and how come from its adapter (`[sessions] reader`); own regular files or databases only, never through a link (`lstat`, `O_NOFOLLOW`), databases opened read-only (`mode=ro`), files of the last 30 days, at most 2000 files of 64 MiB each, zstd unpacked frame by frame and refused past 64 MiB, lines over 8 MiB skipped, at most 100,000 rows; only numbers, times, model names and folders taken; a file kept by size and time is not read again |
| The AI activity log, Collect history, Reports (tasks 074-076) | `activity_log.ActivityLog` (`observe`, `merge_history`, `clean_rows`), `history_import.HistoryImporter`, `reports_ctl.ReportsLibrary` / `generate_topic_report`, `agent_activity_report` | opt-in (`ai_activity_log`, off); day files in `${XDG_DATA_HOME:-~/.local/share}/ai-agents-map/ai-log/` (folder 0700, files 0600 written whole, 2 MiB per day, owner checked, no links), each row re-checked on read (`clean_rows`); history only from own regular files opened with `O_NOFOLLOW`, files changed inside the window, 2,000 sessions, 64 MiB whole or 64 KiB head + 8 MiB tail, 60 s per agent and 180 s in all, Antigravity through `readonly_sqlite`; request topics through `sanitize_topic` (secrets, URLs with credentials, paths); a topic report sends only sanitized entries (no paths, no file contents, ≤ 200 KiB), and topic summaries project and file names, only to a helper the user approved by name (`ai_activity_log_helpers` / `ai_activity_topics_helper`, `reports_ctl.consent_id`/`approved`/`topics_approved`; the local helper's id is a digest of the model server's kind, its port and the model (`local_helper.Candidate.key`; the ids of the agent helpers before 2.4.0, `local-helper:`/`local-helper-v2:`, are dropped by `approved_ids`); checked before the run and again in `ask_with`/`classify_entries`; no helper is trusted for being local, prior `ai_activity_log_online` and `ai_activity_local_topics` are retired without carry-over, and an online one also needs a [rewrite] form without tools); the library is a private SQLite file (stdlib `sqlite3`, lock on its 0700 folder, no links or hard links, newer schema read-only, a damaged one only renamed); "What is it doing?" reads `/proc` of own processes and the tail (512 KiB) of the instance's own session file |
| The euro rate (Settings › Costs › Euro) | `plugin_costs.usd_per_eur(fetch=netfetch.fetch)` | only `https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml`, through `netfetch.fetch` (curl, https, at most 64 KiB, 10 s), at most once a day; only the US dollar rate taken by a pattern (no XML parser) and only between 0.5 and 3; kept owner-only (0600, written whole) in `~/.local/state/omarchy-plugin-ai/exchange-rate.json`; `plugin_costs` itself opens no connection |
| Saved MCP server list | `mcp_registry.refresh_list` (`_kept`/`_trim`, `LIST_MAX_ITEM`, `LIST_MAX_SERVERS`, `LIST_MAX_FILE`) | each entry cut to what `parse` reads (128 KiB at most, else left out); the list in memory stays within 100,000 entries and 96 MiB while it downloads (a full list ends the download); `_write_list` refuses a file over 96 MiB |

### Every place a child process is started

For a complete audit, these are all the `subprocess` / `exec` calls outside `tests/`:

| Where | What |
| --- | --- |
| `setup_service.py` | Bundled SHA-256-pinned local checker (worker/bin/checks.dart) via bounded protocol-2 stdio. One operation per process group, isolated XDG config, cache and state. No apply route. |
| `setup_details.py` | Fixed GIO launcher or website after a click. Local terminals require a fresh worker model check and VTE with no inherited parent environment. |
| `provider_trials.py` | One reviewed CLI request on stdin with a fresh working directory, executable identity and time and output limits. |
| `ai_core.py` `read_bounded_output` | almost every short-lived child (see the table above) |
| `plugin_ai.py` `run_bounded` | AI look-ups, capped, own session |
| `plugin_ai.py` API 2/3 (`ask` → `_ask_agent` → `_run_helper`: the agent's one-shot argv; `helpers`, `choose_helper`, `ask` → `find_command` → `run_bounded([mise, "which", <command>])`; `ask` → `_ask_server` → `_prepare_local` → `_start_server` → `run_bounded([systemctl, "--user", "start", …])`; `helpers`, `ask`, `release_local` → `local_http`: loopback sockets) | vendored with the shared library (one copy for all plugins), **not called by this plugin, except `local_http`** (with `check_peer`, `own_only=True`), which `local_helper.ask` uses for the local helper's one request; no module, entry point or IPC uses any other API 2/3 name, and no API 1 function calls one (`tests/test_ai_helper.py` `test_the_plugin_calls_only_api_1`) |
| `install_ctl.py` `download` | `curl … -- <url>` writing into an already opened `.part` file descriptor |
| `mcp_tools.py` `_Stdio` | an MCP server's own command when the user clicks **Test** or asks for its tools; own process group, stopped afterwards |
| `desktop_omarchy.py` `open_terminal`, `run_in_terminal`, `run_steps_in_terminal`, focus helpers | the terminal launcher (argv; the command line inside it is shlex-quoted), `hyprctl dispatch`, `omarchy-agent-usage-update <agent>` |
| `desktop_generic.py` | the same for other desktops (used only outside Omarchy) |
| `provider_watch.py` | `systemctl --user …`, `lms server start/stop` |
| `project_supervisor.py` `SupervisedProcess.start`, `supervise` | AI Project Center: the supervisor (`python3 -I project_supervisor.py supervise`, own session, reaped through `process_group.end_child`), and inside it the agent's project command (adapter `[project]` argv, no shell) |

## Changes: plan, preview, backup, Undo

![Plans](docs/architecture/plans.png)

A `Plan` holds old and new text of each file (`Change`), commands with their undo commands, links to
add or remove, and files to add. `merge()` combines plans for one preview. `chain()` plans steps that
touch the same files. Nothing is written before the user confirms the preview on the connect page.

![Connecting by drawing](docs/architecture/connect-sequence.png)

## The provider watcher

![Provider watcher](docs/architecture/provider-watch.png)

`provider_watch.Watcher` reads `/proc` once a second (this user's processes only). When a connected
agent starts, it starts that agent's local LLM. After the last such agent has closed and a grace time
has passed, it stops the LLM again. It does not stop an LLM that another program still has a
connection to, or one that was already running before the agent. What it started is kept in
`~/.local/state/ai-agents-map/provider-watch.json`, so this survives restarts. A hidden LM Studio is
signalled through a pidfd taken when it was found, so a reused PID is never hit.

## AI helper and Smart Check

![Smart Check](docs/architecture/smart-check.png)

`smart_check.snapshot` sends names, versions, models, the GPU and the open problems. It never sends
keys, environment variables, headers or settings values, and it is cut to `MAX_SNAPSHOT` characters.
The answer must match `SCHEMA` (at most `MAX_FINDINGS`), is checked by `smart_check.validate` and is
shown as plain text. "Fix it with …" starts the agent in a visible terminal tab (`plugin_ai.task_argv`),
where it asks before each step. Daily AI checks are off by default.

## Tests that cover these points

`python3 -m unittest discover -s tests` (no network, no display). Where to look:

- Plans, backups and Undo in a temporary home: `test_connect`, `test_mcp`, `test_mcp_update`,
  `test_skills`, `test_security` (the agents' security settings: only the one key changes)
- Hostile answers and files: `test_registry_bounds` (registry), `test_gguf_bounds` (GGUF headers),
  `test_mcp_updates` and `test_smart_check` (AI answers), `test_claude_sessions`, `test_usage_box`,
  `test_subagents` and `test_agent_sessions` (session files and databases of every reader, subagent folders: links,
  sizes, an archive too large once unpacked, other accounts, the process tree)
- Hostile names and paths (quotes, `$()`, CR/LF, links): `test_install`, `test_hardening_map_lines`
  (model names, links and `models.ini` in shared model folders), `test_model_move`,
  `test_model_layout`, `test_desktop` (terminal quoting), `test_signin` (API keys)
- `test_no_run_on_open`: only click handlers can reach code that runs an AppImage
- `test_provider_watch`, `test_watch_service`: the watcher's config checks and stop rules
- `test_tab_links`: the header tabs, Ctrl+1/2, the start tab, the departure guards, Esc, and the links
  between the Projects tab and the AI Map; `test_project_center`, `test_projects_ui`,
  `test_provider_config`, `test_activity_reports`, `test_map_3d` for the parity packages

## Where the code comes from

The plugin and the stand-alone app Asterism share one code base. Shared modules are copied in by a
sync tool, and a pre-commit hook refuses drift. For a review this only means that a module can mention
another desktop (`desktop_generic.py`). On Omarchy the code paths are `desktop_omarchy.py`. The agent
facts are the files in `adapters/`; agents and local LLMs are switched on as the signed, data-only
add-ons in the plugin's own `addons/` folder (see "Signed add-ons" above), nothing is loaded from elsewhere.
