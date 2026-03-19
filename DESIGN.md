# cockpit Design

## Goals

`cockpit` is a Python supervisor that builds an operational tmux cockpit on a Linux machine. The local machine runs one persistent visible tmux session for the operator and supervises remote tmux sessions over SSH. Each remote tmux session gets:

- one visible live viewer in the host's top-half terminal area
- one paired long-lived local Codex CLI agent
- one structured control surface exposed through an MCP server

The operator can switch hosts and remote sessions quickly with function keys, inspect live output, and take manual control of a remote pane immediately.

## Key Architectural Decisions

### 1. Outer tmux session for the operator, inner tmux servers for stable layout

The prompt suggested a single local tmux compositor with optional parking. In practice, keeping a fixed top/bottom split while sessions appear and disappear is much more robust if the visible session attaches to dedicated inner tmux servers:

- Outer tmux session: `cockpit`
  - runs on a dedicated tmux socket derived from the configured data directory
  - one window per host
  - each window has exactly two panes:
    - top: attached to the host's viewer tmux session
    - bottom: attached to the selected session's agent tmux session
  - one hidden supervisor window

- Inner viewer tmux server
  - runs on its own dedicated socket derived from the configured data directory
  - one tmux session per host
  - one pane per discovered remote tmux session
  - panes run resilient local viewer wrappers that attach to remote tmux over SSH

- Inner agent tmux server
  - runs on its own dedicated socket derived from the configured data directory
  - one tmux session per remote tmux session
  - a single pane runs the real interactive Codex CLI

This is the tmux-native equivalent of a parking area. It avoids fragile pane moving, preserves long-lived Codex processes, and keeps the visible layout stable.

### 2. Display path and control path are separate

- Display path:
  - viewer wrappers run in the viewer tmux server
  - they attach over SSH to remote tmux sessions for human visibility and intervention
  - SSH defaults include `ForwardAgent=yes`, and `cockpit up` refreshes `SSH_AUTH_SOCK` inside the tmux runtime when launched from a shell with a forwarded agent
  - only remote tmux sessions named `cockpit-*` are considered managed sessions; the supervisor creates `cockpit-main` on first discovery of an empty host, and for real SSH hosts it will recreate `cockpit-main` later if the host is empty again while it stays in agent focus
  - they retry forever with backoff on disconnect

- Control path:
  - Python uses structured `ssh ... tmux ...` commands
  - the supervisor polls every 2 seconds
  - snapshots, diffs, and agent actions use tmux control commands instead of screen scraping

### 3. Polling is the source of truth for v1

The supervisor polls each configured host every 2 seconds. Each cycle:

1. discover current tmux sessions on every host
2. sync SQLite runtime state
3. create/remove viewer panes
4. create/archive agent sessions
5. capture the active pane snapshot for every session
6. compute settled state
7. update operator status and agent-facing files

This is intentionally simple and resilient.

### 4. Scoped MCP per paired session

Each Codex agent gets the same Cockpit MCP server definition, but the launch environment sets:

- `COCKPIT_STATE_DB`
- `COCKPIT_SESSION_KEY`

The MCP server only operates on the session identified by `COCKPIT_SESSION_KEY`. That prevents accidental cross-session control.
For routine shell interaction, `send_text()` submits by default so a command like `ls` requires one MCP tool call instead of `send_text()` plus `send_keys(["Enter"])`. Agents can still opt out with `submit=false` when they intentionally want to stage text without executing it yet.

### 5. Write ownership is explicit and enforced

Every remote session has a write-lock state:

- `agent`
  - agent writes are allowed if the agent has re-read current state
- `human`
  - agent writes are blocked

`F3` toggles focus in the outer visible window:

- focus top viewer pane -> write owner becomes `human`
- focus bottom Codex pane -> write owner becomes `agent`

`F5` toggles the supervisor auto-wake loop for the currently selected host:

- enabled -> idle local supervisors may be nudged after the configured timeout
- disabled -> idle nudges are suppressed for that host and the outer status line reports `Wake off` in red

Changing hosts preserves the operator's current top/bottom focus mode across hosts. If the operator was focused on the remote pane, Cockpit relinquishes human ownership on the previously selected host and transfers that human ownership to the newly selected host instead of leaving a hidden background host blocked.
When focus stays `remote`, changing sessions on the same host transfers human ownership to the newly selected session instead of leaving it on the old one.
Session selection wraps within the host-local ordered session list, so moving backward from the first session selects the last session while keeping the same remote-focus ownership semantics.
If the newly selected host is currently empty, Cockpit keeps that host selected in `remote` focus with no selected session; when a session later appears on that selected host, discovery assigns it to the operator automatically.
The operator can still use `F3` on an empty selected host. That toggles `focus_mode` between `remote` and `agent`, switches the active placeholder pane in the outer window, and determines whether a later returning session is claimed as `human` or left `agent`-owned.

The lock change increments a `write_epoch`. Read MCP tools record the latest observed epoch. Write MCP tools only succeed when:

- owner is `agent`
- the agent has observed the current epoch

This prevents stale writes after the operator takes over.

## Runtime Components

### Config and inventory

Static host inventory lives in YAML:

- SSH alias / target
- Google account list for Codex login and rotation
- optional ssh options
- optional remote tmux socket
- optional default shell

For v2 operator ergonomics, the primary config path is now the app-owned runtime file:

`~/.local/share/cockpit/config.yaml`

`cockpit` with no arguments launches an interactive setup flow on first run. Manual YAML editing remains possible, but it is no longer the primary operator path.

The setup flow uses a simple add/edit/remove host editor rather than asking for a fixed host count up front.
For normal SSH hosts, the only required field is the alias itself, for example `ai`. Runtime detection fills in display name and hardware facts after the first successful connection.
Configured Google accounts use the same add/edit/remove setup pattern so operators can change the rotation pool without re-entering a fixed count.

### SQLite state

SQLite stores:

- host inventory copies
- discovered remote sessions
- selected host and selected session
- write ownership and epoch
- snapshot state and settled diffs
- audit logs
- agent workdir mappings
- reconnect and poll status
 - pending retry state for account-rotation recovery

### Agent workdirs

Each remote session gets a persistent local workdir under:

`~/.local/share/cockpit/agents/<host_alias>/<remote_session_id>/`

Files written there include:

- `bootstrap.md`
- `metadata.json`
- `remote_codex_supervisor.md`
- `remote_login_workflow.md`
- `remote_codex_launch.md`
- `remote_login_accounts.json`
- `memory.md`
- `snapshot.txt`
- `settled_delta.txt`
- `actions.jsonl`

Codex launches in that directory, so `codex resume --last` can recover prior context by working directory.
The local agent is prompted as a cheap supervisor for the remote `codex` session, not as a peer worker, so the default behavior is to trust the remote worker, keep it healthy, and keep it moving instead of redoing the engineering work locally.
The local supervisor model is configurable with top-level `local_agent_model` and defaults to `gpt-5.4-mini`; the remote launch recipe remains on `gpt-5.4`.
The per-agent policy also gives the local supervisor an explicit remote launch recipe: relaunch remote `codex` with `--dangerously-bypass-approvals-and-sandbox` so elevated commands and other shell actions are not stalled on approval prompts.
The local Codex pane itself is launched with the same dangerous-bypass flag so the supervisor is not slowed down by approval prompts while repairing the remote session.
For remote auth repair, the primary path is a structured MCP tool that copies the selected local account auth file to remote `~/.codex/auth.json`. Browser login is only a fallback if the copied auth is rejected.
The supervisor also keeps an idle timer for each local Codex pane. After 30 seconds of unchanged prompt-state output, it injects a short supervisory nudge telling that agent to review the paired remote terminal, trust the remote worker to be smarter on the main task, and keep it moving instead of waiting for user input by default. That timer resets on real local activity, if the local agent has not yet returned to a prompt, or while the remote Codex pane still looks actively busy. The outer tmux status line reports this state as `Wake remote`.

### Agent homes and Google accounts

Each remote session also gets a stable HOME under:

`~/.local/share/cockpit/homes/<session_key>/`

The HOME contains a `.codex/auth.json` that is symlinked or copied from the currently selected Google account home under:

`~/.local/share/cockpit/accounts/<account_key>/home/`

This keeps Codex auth separate from the session workdir while still letting Cockpit switch an agent from one Google account to another without changing the agent's durable workdir.

## Supervisor Lifecycle

### `cockpit up`

1. load config
2. initialize runtime directories and SQLite
3. stop any existing hidden supervisor so stale in-memory config cannot keep mutating the layout
4. create or reconcile the outer tmux session and per-host windows, repairing missing or dead display panes when needed
5. create the hidden supervisor window
6. install function-key bindings
7. start the async supervisor loop inside the supervisor window

Once running, the supervisor also treats per-session agent tmux panes as disposable runtime state. If an agent session exists but its pane is dead or no longer running the Python launcher, the supervisor recreates that agent tmux session in place.
The same principle applies to inner viewer tmux panes: panes with the wrong title, a dead process, or the wrong process are removed and recreated from the current discovered remote-session set. If an entire viewer tmux session or agent tmux session disappears while the supervisor is running, the next poll recreates it. If the whole local viewer or agent tmux server disappears, the next poll recreates that server implicitly by recreating the needed sessions.
Selected outer host panes are also refreshed during normal polling. If the visible top or bottom pane is still present but no longer running the Python attach wrapper, it is respawned in place with the correct command.
If a remote host's tmux server is gone, v1 treats that as an empty host rather than a transport failure. The existing sessions for that host are archived, the top viewer switches to the empty-state placeholder, and the paired local agents are stopped. When the remote tmux server comes back and sessions reappear, discovery recreates the viewers and agent sessions automatically.

### `cockpit`

The normal entrypoint is now just:

`cockpit`

Behavior:

1. if no config exists, run interactive setup
2. if the outer tmux session already exists, attach to it
3. otherwise ensure configured accounts are logged in when the operator opts in
4. bring the cockpit up and attach

### `cockpit attach`

Attaches to the outer visible tmux session.

### `cockpit down`

Kills:

- outer `cockpit` tmux session
- inner viewer tmux server
- inner agent tmux server

Persistent workdirs and SQLite state remain.

## Remote tmux model

Remote discovery tracks sessions by:

- `host_alias`
- remote tmux `session_id`
- remote tmux `session_name`

Once discovered, control commands target stable tmux IDs. Session renames update metadata and pane labels, but do not create a new logical session or a new paired agent because the tmux session ID remains the source of truth. By contrast, if a session disappears and a later tmux session reuses the same human-readable name with a different tmux session ID, Cockpit treats that as a new logical session and creates a fresh paired agent.
If a host goes completely empty and a later tmux server reuses the same tmux session ID, Cockpit currently treats that as the same logical session and reuses the paired agent mapping, because tmux session ID is the strongest identity signal the v1 design tracks across discovery cycles.

For v1, the paired control target is the active pane in the session's active window. That keeps the model simple while still supporting:

- status
- capture
- send text
- send keys
- interrupt

This limitation is documented in the README.

## Settled snapshot algorithm

Every poll:

1. capture raw text from the active pane
2. normalize it
3. hash the normalized text
4. if the hash differs from the prior poll, mark the session dirty
5. if the hash matches for one consecutive poll, mark it settled
6. compute a diff from the prior settled snapshot

Persisted state includes:

- last raw capture
- last normalized capture
- last settled capture
- last settled diff
- timestamps

Agents use settled state by default.

## Google login and token rotation

Cockpit uses deterministic browser automation adapted from the `multishell` Google/Codex login flow:

- `codex login --device-auth` is started in an isolated account HOME
- the OpenAI device flow URL and device code are parsed directly from Codex output
- Playwright drives the Google sign-in flow and workspace consent without any local hosted model

For token exhaustion, Cockpit intentionally copies the simple detection `multishell` uses:

- `out_of_tokens`
- `out of tokens`

When a visible Codex pane for a session shows one of those markers:

1. the exhausted account is moved to the end of the global configured order
2. replacement accounts are tried in that rotated order until one is ready
3. the agent HOME auth link is updated
4. the agent tmux session is restarted

This is intentionally conservative for v1. Rotation is per affected agent session rather than a global forced cutover of every agent that happens to share that account.
The dedupe key is the combination of session, current account, and visible exhaustion signature so identical `out_of_tokens` text on successive accounts still rotates forward correctly.
If selecting or preparing the next account fails, the supervisor persists a retry state for that exhausted `(session, account)` pair and retries quietly with backoff while the same exhaustion signature remains visible.
That retry state also survives supervisor restarts, so pending account recovery resumes after `cockpit up`.

## Demo Mode

`cockpit demo` provisions 2-3 local fake hosts using separate local tmux sockets. Each fake host runs demo tmux sessions that print changing output. The supervisor treats them like remote hosts through a local transport adapter.

The demo validates:

- discovery
- session churn
- viewer layout updates
- agent creation
- settled snapshot capture

## Risks and Tradeoffs

- The visible bottom area is a nested tmux client attached to an agent session rather than a raw pane moved around. This is intentional; it is simpler and more reliable.
- The control path targets the active pane of the active window in each remote session. Multi-pane per-session fine-grained control can be added later.
- Automatic prompt injection into visible Codex panes is not used for the production path. The MCP server is the supported control path. Any future prompt injection should remain experimental and disabled by default.
