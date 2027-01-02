# Shared watcher operations

Requires Python's standard library, `gh`, `git`, and an authenticated Codex or Claude CLI. Supports
macOS/Linux (POSIX locks/process groups). State lives in
`~/.local/state/babysit-pr`. Every command accepts `--home PATH` before the
subcommand; use one home to share the global concurrency limit.

## Ownership

Registration is inactive. Automatic exit and release is the default for Codex,
Claude and agy in herdr when handing off a watch; no separate automatic-exit
request is needed.
Respect an explicit manual-exit or live foreground monitoring preference.
Using the shared `--home`, `handoff WATCH_ID --pane PANE` schedules a detached
helper from the registered conversation. Include its unique marker in
the final response and finish the turn. The helper verifies the saved turn has
completed, the marker is visible in the target pane, the original foreground
process is unchanged, and the composer is empty. It sends Ctrl-D, confirms Claude’s exit prompt if needed, preserves
the shell/pane, and releases only after the original process has exited.

Automatic handoff recognizes the Codex TUI's faint “Ask Codex to do anything”
placeholder and Claude's empty “❯” prompt between its two horizontal rules. A
Codex turn is complete at its rollout `task_complete` event, a Claude turn at
the transcript's `turn_duration` record. Draft input, queued questions, dialogs,
scrollback, a new turn, or an unknown layout cancels the handoff. Checks
immediately before sending reduce the window for input races; herdr does not
offer an atomic conditional key send. After turn completion, a missing final
marker or blank/missing input area gets up to five seconds to render, bounded
by the handoff timeout. Each retry rechecks ownership, process identity, and
unchanged idle session state. Draft input and other cancellation conditions
still stop immediately. The audit retains the first and last failed ANSI
screens and the latest screen for diagnosis. Avoid typing into the pane during
the brief handoff. Claude asks for a second Ctrl-D within about a second; the
helper repeats the key only while the original Claude process is still the pane
foreground and shows that hint. Before confirming, it rechecks ownership,
process identity, transcript state, and the empty composer; it never repeats
a key after observing the shell. As with the initial key, these checks cannot
eliminate the race between inspection and key delivery.

Otherwise, exit the original CLI with Ctrl-D and run the returned `release_argv`
command. A headless caller may release after its original agent process exits.
Release transfers session/worktree ownership to the service. Service locks protect
its workers; they cannot lock a manually launched TUI. Never manually release a
live conversation. `release` refuses from inside the watched conversation (its
`CODEX_THREAD_ID`, `CLAUDE_CODE_SESSION_ID` or `CLAUDE_SESSION_ID`), and for a Claude
watch from a Claude Code session that names no conversation; another agent's session
may release a watch whose conversation has exited. Each repair holds a flock (`scripts/session_locks.py`), one lease
per machine and session owned by the controller, which every supervisor home there
contends for: a local session's lock lives in `CLAUDE_CONFIG_DIR`/`CODEX_HOME` (agy's
`~/.gemini/antigravity-cli`) under
`babysit-pr-locks/`, a worker machine's in
`~/.local/state/babysit-pr/session-locks/<machine>/` on the controller. The same
session id on two machines takes two leases. A `<session>.orphan` file beside a
worker session's lock keeps it held until cleared.

For Codex, the guardian runs `codex exec ... resume SESSION_UUID -` for each repair and exits.
With `--pane PANE`, herdr submits the bounded runner in the original shell and
streams agent output both to that terminal and the dashboard log. This applies
to repairs and successful-CI continuations. No interactive harness stays alive
between wakes. Pause before using the owned shell prompt; leave it empty while
watching. A busy/missing/replaced pane blocks the watch without a hidden fallback.
Pane moves are followed by stable terminal ID. Replaying an attempt command from
shell history cannot repeat the agent work. `--headless` is an explicit opt-out.

For an existing watch, use `--home STATE_DIR bind-pane WATCH_ID --pane PANE`.
Registration now requires `--pane PANE` or explicitly requested `--headless`.
Select `--agent claude` to resume Claude instead of Codex; the pane must match
that agent kind. Claude uses `claude --print --resume SESSION_UUID`, streams
readable text/tool output into the original pane, and saves its raw JSON stream
in `agent.log`. A final structured result must match the original session UUID.
Permission denials, CLI errors, or missing/invalid results block the watch.
For another subscription login, add `--claude-account NAME` at registration.
Names refer to `~/.claude/accounts/NAME` (`default` selects `~/.claude`). The
recorded transcript store and literal `CLAUDE_CONFIG_DIR` value are retained on
the watch and restored for every repair, before acquiring the session lock.
Without a name, registration searches the known stores and infers the directory
from the transcript; `--rollout` resolves an ambiguous session. Create a named
login with `scripts/claude-account login NAME`. Existing watches without a saved
directory continue to use their original environment behavior.

### The Antigravity CLI (agy)

What babysit needs from each agent, and how Claude Code, Codex and agy meet it, is
set out in [agent-interactions.md](agent-interactions.md).

Select `--agent agy` to resume an Antigravity CLI conversation. Babysit only ever
runs Google's unmodified `agy` binary, through the interfaces the [Antigravity
Additional Terms](https://antigravity.google/terms) permit: the interactive TUI and
headless print mode. Section 6 of those terms forbids using Antigravity's credentials
(its OAuth token) in any other software, modifying or bypassing the runtime, using it
as a raw model proxy, and sharing or pooling one person's entitlement; a violation
suspends Antigravity access. So:

- Nothing in babysit reads, copies or forwards `~/.gemini/antigravity-cli/antigravity-oauth-token`
  or calls Antigravity's services itself. A Claude or Codex sandbox may run that
  machine's own `agy` with its own sign-in (see the sandbox section), never another's. Model choices come from `agy models`; there
  is no Antigravity usage meter.
- There are no Antigravity accounts to switch between, and agy runs on this machine
  only: placement never sends it to a worker, `wt --agy` on a worker is refused, and
  so is a watch there. Another machine would need its own `agy` sign-in, which
  babysit never copies (a token seen from many hosts also looks like a stolen one).
- Each repair is one bounded `agy` process. Keep the number of agy agents running at
  once modest: one account's parallel runs hit per-minute rate limits.

A repair runs `agy --print= --conversation SESSION_UUID --input-format stream-json
--output-format stream-json --json-schema SCHEMA --dangerously-skip-permissions` in
the OS sandbox (`sandbox.agy_launcher`: babysit-bwrap with `--agy-home=~/.gemini`
on Linux, Safehouse with `~/.gemini` granted and `--enable=keychain` on macOS). The
prompt goes on stdin as
one stream-json user message (`prompt.ndjson` beside `prompt.txt`), readable text
and tool calls stream into the original pane, the raw events go to `agent.log`, and
the one `result` event must name the original conversation, report `SUCCESS` and
carry a valid `structured_output`. A watch records no model: the conversation keeps
its own unless the watch names one.

agy exports no conversation ID to the commands it runs. Without `--session`,
registration takes the conversation agy records in `cache/last_conversations.json` for
exactly `--cwd`, and only while an agy process holds its flock on
`presence/<id>.lock` (the file stays after agy exits; on Linux the lock is looked up in
`/proc/locks`, never taken). `release` is refused while agy holds it, since agy cannot
name its conversation to the release check as Claude and Codex do. Either way
the conversation must be in agy's index (`conversation_summaries.db`, read read-only)
as a top-level conversation whose workspace is the worktree or inside it. Its lock
lives in `~/.gemini/antigravity-cli/babysit-pr-locks/`. herdr recognizes agy panes
itself but takes no session for them (its agy detection ignores
`report-agent-session`), so babysit fills in each local agy agent's session in
herdr's answers the same way registration finds it; two agy agents in one
directory are left without one. herdr-core finds the session the same way. A handoff
is scheduled only from the conversation agy holds open in the watch's worktree.

agy draws its composer as a ">" line between two rules, with its placeholder in
grey (colour 8: SGR 90 from the terminal, `38;5;8` as herdr reads it) and typed text
in the default colour or, for a slash command, blue. Its footer, below the
composer, says `esc to cancel` while a turn runs or a menu is open, `Press up to edit
queued messages` while messages wait (each listed above the composer with `(alt+m to
send immediately)`), and `N task(s) · /tasks` while background tasks run, whose end
can resume the turn; any of them, or a leftover `press ctrl+d again to exit`, holds
an exit. agy is always asked to leave with a typed `/exit`, and Enter follows only
once its composer holds exactly that, as for a Claude on a worker; on herdr-core it is
submitted whole. agy exits on `/exit` at once, even with tasks running.

`wt --agy` starts `agy --dangerously-skip-permissions [--model M] [--effort E]
--settings '{"trustedWorkspaces":[CHECKOUT]}' -i "$(cat BRIEF)"` in the sandbox.
agy asks whether to trust an untrusted folder before it reads the brief, and the
conversation it opens meanwhile records no workspace, so the transcript viewer cannot
list it. The trust goes on the line rather than into agy's `settings.json`: agy applies
`--settings` to that session only, and it holds where the settings file cannot be
written (a `wt` inside Safehouse, a worker's line built on the controller). agy trusts
exactly the listed directory, not one below it, so resumes and restarts name the
directory they start agy in. On macOS the line calls `safe agy …` itself, with
`"$HOME"/.gemini` added to `SAFEHOUSE_ADD_DIRS` and `keychain` to `SAFE_ENABLE`, rather
than assuming an `agy()` shell function like `claude()` and `codex()`. Safehouse has no
agy profile, so it does not add the Keychain it adds for the agents it knows; without
it, `gh` cannot read its keyring token and git's credential helper fails.

agy writes each conversation's steps, one JSON object per step as it finishes, to
`brain/<id>/.system_generated/logs/transcript_full.jsonl`; babysit only reads that
file, as it reads Claude's and Codex's. It is the watch's recorded transcript
(`rollout`): a turn starts at a typed `USER_INPUT` step (the text inside agy's
`<USER_REQUEST>` wrapper) and is complete at a model step that calls no tool, or only
`finish`, as print mode ends one. The "You did not call any tools" step print mode adds
is not a prompt. The transcript viewer lists a checkout's agy conversations from that
file with the workspace agy's index records, and shows prompts, replies, tool calls
with their output (the outputs follow their calls in order) and API errors; agy's
thinking and injected system steps are left out. A recorded agy conversation resumes
from the composer with `agy --conversation <id>` on the machine that recorded it. The dashboard
keeps parsed agy transcripts in its archive like the others, but not the raw file:
that file alone would not bring a conversation back. Quitting when done
(`--exit-when-done`, and a message sent with **Quit the agent when it is done**),
**Quit agent**, **Change agent…**, and restarting a running agy with another model or
effort (`agy --conversation <id> --model …`) or, in Safehouse, other grants work as
for Claude: the launch's conversation is the one agy's index records for the
worktree whose transcript was written since. A running agy's model is read from its
command line, else from its transcript's newest reply.

agy asks with its `ask_question` tool, which the transcript records as soon as it is
called (`questions: [{question, options, is_multi_select}]`) and answers as its output,
one `A<n>: …` line per question, several choices joined with ", ". The viewer shows
the questions, then those answers. herdr calls agy blocked while its dialog waits (and,
briefly, done while a written answer's field is open). The dialog shows one question
at a time, "Question 2/3: …" above numbered options (`[ ]` boxes for a multiple-choice
one) and a final "Write-in...". A digit picks a single choice and goes on to the next
question, or submits them all on the last; a multiple-choice question's digits toggle
its boxes, → goes on and Enter submits on the last; the write-in's digit opens a "Your
answer:" field that Enter goes on from, or submits. The dashboard answers in that way,
each question only once the dialog shows it as agy numbers it: while a model retries,
say, keys would reach the composer and be queued as a message instead.

On a worker, agy runs with that worker's own sign-in: run `agy` there once and sign in,
as `codex login` is run on each worker. babysit never copies `antigravity-oauth-token`
(or the keyring) anywhere, and reads none of it. The worker's probe reads its agy state
itself: sessions and transcripts under `~/.gemini/antigravity-cli/brain`, turns, watch
registrations (`session_info`), and, since herdr names no agy's session, the
conversation each agy holds open in its directory (`agy_sessions`, from
`last_conversations.json` and the presence flock in `/proc/locks`), which the
controller fills into herdr's answers about that worker. Launches, resumes, restarts
with other grants, quitting when done, handoffs and repairs work there as for Codex.
A sandboxed agy's broker finds its conversation from the presence lock its own agy
process holds, and refuses requests for any other. A cross-agent review may ask for
agy as reviewer, or be asked for from an agy sandbox; the worker's agy is checked as
signed in with `agy models`, which fails with "Please sign in" otherwise. An agy
conversation is not moved between machines: it lives in agy's own index there.
While a dashboard is open, the daemon also reads subscription usage for Codex and
each Claude login (at most every 5 minutes, off its loop thread) into
`llm-usage.json`; the dashboard uses it to default new tasks to the login with
the most quota left.
The shared watcher handles CI waiting without LLM calls. Repairs keep the saved
conversation and existing worktree.

## Controls

For the local dashboard:

```sh
python3 <skill-dir>/scripts/pr_supervisor.py dashboard --open
```

It serves `http://127.0.0.1:8765` and refreshes saved watcher state every five
seconds. Search/filter watches, select one for CI details and the latest repair
logs, or expand the watcher service log. Select a watch and click **Cancel watch**
to stop it. A running repair finishes first; the dashboard shows cancellation
pending until it exits. Ended watches remain available under the Ended filter;
the five-second poll carries only their overall CI result, and selecting one loads
its check and failed-job lists. Cancellation uses the same stop action as the CLI. The dashboard uses Python's
standard library; no GitHub polling or agent runs are added. Ctrl-C stops the
dashboard while monitoring continues. `--port PORT` changes the port;
`--home PATH` before `dashboard` selects an existing watcher state directory.
An absent database shows an empty dashboard; access failures show an error.

For private tailnet access, publish the dashboard as a Tailscale Service from a
host tagged, for example, `tag:server` (service hosts must be tagged nodes). With
`TAILNET` standing for your tailnet's DNS name:

```sh
python3 <skill-dir>/scripts/pr_supervisor.py dashboard --allow-host babysitter.TAILNET.ts.net
tailscale serve --service=svc:babysitter --https=443 http://127.0.0.1:8765
```

The watcher's default home is `~/.local/state/babysit-pr`, so commands need no
`--home`. Keep the home out of `/tmp`: macOS `tmp_cleaner` deletes `/tmp` files
that go unread for three days.
Open `https://babysitter.TAILNET.ts.net/` from the tailnet. The Python server
stays bound to loopback and accepts only the listed Host header. Services are
tailnet-only and cannot be exposed through Funnel; do not enable Funnel on the
host either. A policy file's `autoApprovers.services` can approve `svc:babysitter`
and `svc:collie` for `tag:server`; a service must be defined on the admin console
Services page before the host advertisement registers. Remove the route with
`tailscale serve clear svc:babysitter`. The dashboard process must remain running.

Every device the tailnet policy lets reach the service can use the whole dashboard,
including worker machines, which reach it for `/api/worker/` (see "Watches on
workers"). The Host check is no boundary against them: `tailscale serve` picks the
service by TLS server name and passes the client's Host through. What it does replace
is `X-Forwarded-For`, which it sets to the tailnet address the request came from. A
request whose `X-Forwarded-For` is any registered machine's `tailnet_ip` (enabled or
not) may only POST `/api/worker/register` or `/api/worker/handoff`, exactly those
paths; every other method and route, static files included, answers 403. A request
with more than one `X-Forwarded-For`, or one that is not a bare address (a port,
brackets, a zone, a list), did not come from the proxy and is refused the same way.
When `machines.json` cannot be read, every request carrying `X-Forwarded-For` is
refused too, except those two worker POSTs, which the token and address checks below
then refuse. Requests without that header come from this machine directly (the
controller's own tools) and are not fenced. `tailscale serve` answers on IPv4 and
IPv6, so record both of a worker's addresses: one recorded without the other leaves
the other family unrecognised. The dashboard prints a warning at startup naming
workers without an IPv4 and an IPv6 `tailnet_ip`, `/api/machines` shows them with
`fenced: false`, and `worker-token` warns when it issues them a token.

`--require-tailscale-user` (off by default) also refuses, through the proxy, every
request but `/api/worker/` that lacks `Tailscale-User-Login`. `tailscale serve`
(checked against 1.102.4, `ipn/ipnlocal/serve.go`) deletes any `Tailscale-User-*`
header the client sent, then sets them only for a device owned by a user, never for
a tagged node, so this keeps every tagged node out, a worker without `tailnet_ip`
included. It also keeps out tagged browsers, such as the controller's own browser
when it opens the tailnet URL (it is `tag:server`); use `http://127.0.0.1:8765`
there.

Collie can be published the same way as `svc:collie` at `https://collie.TAILNET.ts.net/`
(`tailscale serve --service=svc:collie --https=443 http://127.0.0.1:8787`), with
`COLLIE_PUBLIC_HOSTS=collie.TAILNET.ts.net`, `COLLIE_SKIP_SERVE=1`, and
`COLLIE_PUBLIC_URL=https://collie.TAILNET.ts.net` in Collie's `.env` so Collie
accepts that Host and does not publish its own node route on restart.

Dashboard workspace links point at `COLLIE_PUBLIC_URL` from the dashboard's own
environment, falling back to Collie's loopback default `http://127.0.0.1:8787`.
Set the same value for the dashboard process, for example in its launchd plist's
`EnvironmentVariables`.

```sh
python3 <skill-dir>/scripts/pr_supervisor.py status
python3 <skill-dir>/scripts/pr_supervisor.py handoff WATCH_ID --pane PANE
python3 <skill-dir>/scripts/pr_supervisor.py pause WATCH_ID
python3 <skill-dir>/scripts/pr_supervisor.py release WATCH_ID
python3 <skill-dir>/scripts/pr_supervisor.py stop WATCH_ID
python3 <skill-dir>/scripts/pr_supervisor.py start
```

Pause/stop let an in-flight repair finish. Wait for `paused`/`stopped` before
editing or manually resuming the conversation. Release resumes a paused/blocked
watch after its cause is resolved, preserving history and the remaining budget.
A stopped/closed watch can be registered again with fresh explicit scope.

Pause/stop also cancel a pending automatic handoff. Its default timeout is ten
minutes (`handoff --timeout SECONDS`). Failures return to `awaiting_release` with
a reason in `status`; inspect `handoffs/TOKEN.audit.json` and `.log`. A crashed
handoff may remain `handoff`: pause it and inspect the pane before manual exit
and release. An attempted handoff is never replayed, because a repeated Ctrl-D
could exit the shell. The final response reports scheduling, not confirmed exit.

`start` restarts the shared daemon after logout/reboot/failure. No login service
is installed. `release` starts it too. The dashboard's Services dialog does the same
restart from the page, and can also restart a launchd-owned dashboard onto the
checkout's current code. The daemon lock prevents duplicate services.
`serve --max-workers 2` runs it in the foreground; `start --max-workers N` sets the
limit when launching a new daemon. An existing daemon keeps its current limit.

Repair guardians survive watcher restarts and enforce their own timeouts. The
restarted service reconciles durable results without replaying ambiguous pushes.
A missing result after timeout plus a grace period blocks for inspection.

Repair guardians clean up their agent's process group on completion, timeout,
SIGTERM, and SIGHUP, including headless repairs. Bounded workspace and herdr
commands likewise clean up their own process groups on exit or errors. This
does not cover children that deliberately detach into another process group,
or a guardian killed with SIGKILL. A process parented by launchd is not by itself
evidence of a leak: terminal prompt plugins can intentionally detach workers.

A repair of a watch on a worker keeps its guardian here and runs only the agent
there (`scripts/remote_repair.py`). The guardian holds an ssh connection to the
worker half (`pr_supervisor.py _repair_worker`), whose stdin is its lifeline: when it
ends, the worker half stops the agent's process group (5 s grace). SIGTERM or SIGHUP
to the guardian ends the lifeline first, waits up to 15 s for the worker half to
exit, stops the ssh client and then asks the worker to cancel (`_repair_cancel`); a
guardian killed with SIGKILL ends the lifeline too. So, unlike a local repair, a
remote one does not survive a controller restart, reboot or network loss: it is
killed there, its watch blocked, and a later release retries it; nothing reattaches.
The worker enforces the repair timeout; the guardian gives ssh 60 s more, and the
service's own missing-result grace remains the backstop. When ssh fails mid-repair
(exit 255 or that timeout), the guardian cannot tell whether the agent still runs:
the watch is blocked as "unreachable mid-repair", and a tombstone beside the
session's lease keeps the session held (no repair, no dashboard resume) until the
service, once a minute, finds on the worker (`_repair_status`) that the run has a
result or its worker half is gone. A worker's sshd with `ClientAliveInterval 15`
and `ClientAliveCountMax 4` (provisioning sets it) ends a partitioned session's
lifeline within about a minute.

### Dashboard sign-in

`dashboard` takes `--auth report|enforce|off` (default `report`), `--auth-home DIR`
(default `~/.config/babysit-pr-auth`) and `--oidc-config FILE`. Report mode turns on
only once `AUTH_HOME/oidc.json` exists, and it refuses nothing. It counts each request
that enforce mode would refuse, by method, route and credential kind, and logs a line
at most once a minute per route and kind, never with a key, cookie or query string.
Enforce answers 401 without a credential and 403 when a key's scope does not cover
the route. It refuses to start until Phase 2 moves the worker, extension and push tokens
out of the sandbox-writable state home. The static shell, `/auth/*` and `/api/session` stay public. Worker,
extension and push-device routes keep checking their own tokens.

- **Login:** `GET /auth/login` → Keycloak (confidential client, PKCE S256, state and nonce) → `GET /auth/callback`. The callback validates the RS256 ID token and requires the `babysitter-admin` client role. It then sets an `HttpOnly; SameSite=Strict` session cookie, `Secure` everywhere but plain-http loopback. Sessions last 7 days idle and 30 days absolute on https, and 1 h idle and 8 h absolute on plain-http loopback. `POST /auth/logout` with `X-Babysit-Action: logout` ends the session and returns Keycloak's end-session URL.
- **Keys:** `bsk_<kind>_…`, stored as SHA-256 with scopes, sent as `Authorization: Bearer`. Manage them with `auth keys create --kind read|admin|worker|ext|push [--scope …] [--expires-days N]`, `auth keys list` and `auth keys revoke ID`. `auth admin-key [--rotate]` writes `AUTH_HOME/admin-key` (0600). `auth launch-key --agent A --cwd D [--origin user|cron|subtask]` mints a 7-day launch key whose binding records who started the agent.
- **Break-glass:** `auth login-link [--port 8765]` prints `…/auth/break-glass#t=…` links. Each is valid once for 10 minutes and gives a 12-hour session, with Keycloak up or down.
- **Report:** `auth report [--reset]`, `GET /api/auth-report` and `auth` in `/api/status`.
- **Sessions:** `auth sessions list` and `auth sessions revoke ID|--all`. A revocation reaches a running dashboard within a minute, or at its next idle-time renewal.

Every `auth` command refuses to run inside a Seatbelt sandbox. The Keycloak client
settings and `oidc.json` format are in [auth.md](auth.md).

## Fork and branch CI

To continue the original task after green CI, add `--on-green 'AUTHORIZED_TASK'`
when registering. For an existing watch:

```sh
python3 <skill-dir>/scripts/pr_supervisor.py --home STATE_DIR on-green WATCH_ID \
  --instructions 'After verifying CI, finish the already requested draft PR.'
```

This continuation runs once, even if CI is already green when armed. A completed
continuation is not repeated on subsequent commits or service restarts. It shares
the repair budget/timeout. Missing checks, pending work, failures, conflicts, or
unprocessed reviews defer it. Blocked outcomes keep it pending for intervention.
Ordinary monitoring still continues afterward. Upgrading a running supervisor
requires restarting that service; existing repair guardians survive the restart.

Select the CI source at registration (also supported by `gh_pr_watch.py --once`):

```sh
# Upstream reviews/conflicts, Actions from the PR's source fork:
python3 <skill-dir>/scripts/pr_supervisor.py register --pr PR_URL --ci-repo head \
  --cwd /absolute/worktree --session SESSION_UUID --pane PANE --instructions 'AUTHORIZED_SCOPE'

# Branch on a fork, with no PR required:
python3 <skill-dir>/scripts/pr_supervisor.py register --repo OWNER/FORK --branch BRANCH \
  --cwd /absolute/worktree --session SESSION_UUID --pane PANE --instructions 'AUTHORIZED_SCOPE'
```

`--ci-repo OWNER/REPO` explicitly selects another Actions repository for a PR.
`head` resolves and pins the source repository at registration. `--repo` alone
selects the PR repository; it does not redirect a PR's CI to a fork.
Branch mode requires `--repo` and excludes `--pr`/`--ci-repo`.

Actions queries filter by exact SHA and branch, with pagination. The newest run
of each workflow/event supersedes older dispatches for that commit; rerun attempts
remain distinct failure events. Failed matrix jobs can wake repairs before the
whole workflow completes. Logs and authorized reruns target the selected CI repo.
No matching runs stays waiting; skipped/neutral runs alone do not mean green.
Only Actions is monitored in these modes. Fork green is not PR merge readiness.

Branch mode follows the remote head on every poll and rechecks it before repairs.
Unexpected local/remote differences block repairs. A deleted or inaccessible
branch eventually blocks after the normal poll-error budget. There is no PR
closure to end the watch: it continues after green until stop or a blocker.
To change a registered watch's source, stop it and register the intended scope
again. Existing registrations keep their source; no watch starts during a skill
update. See [GitHub's workflow-runs API](https://docs.github.com/en/rest/actions/workflow-runs)
for branch/SHA filters and run metadata.

## Permissions and scope

For Codex, registration records the rollout's latest model and sandbox mode. Repairs use
noninteractive approval policy `never`; permission failures become blockers.
Workspace-write adds the linked worktree's git common directory for commits.
A launcher that runs through Agent Safehouse always gets `danger-full-access`:
Seatbelt profiles cannot nest, so Codex's own sandbox fails every command with
`sandbox_apply: Operation not permitted`, and Safehouse already contains the
process, just as the user's `safe codex` shell function does. A launcher that
runs through `scripts/babysit-bwrap` gets the same, for the same reason: the
external sandbox is the boundary.
Start the watcher under the same authorized external sandbox as the original
session. For a verified existing launcher, use a JSON argv prefix:

```sh
--codex-command '["/absolute/existing-launcher", "codex"]'
```

Use this machine's actual authorized invocation. Do not invent wrapper arguments,
copy bypass flags, or escape a denied sandbox. Shell functions are not executable
launchers. The service inherits startup environment; restart to pick up changes.

For Claude, registration validates a top-level saved transcript and preserves its
model. This user's default executable launcher is `scripts/claude_safehouse.zsh`.
It sources the existing `~/.config/safehouse/safe.env`, uses the verified
`--enable=playwright-chrome` and Python IPC profile, and executes Claude with the
same `--dangerously-skip-permissions` option as the user's shell function.
Safehouse supplies containment; `dontAsk` must not override that existing setup.
Missing configuration or a Safehouse failure aborts; there is no unsandboxed
fallback. The launcher passes the repair marker, existing cmux environment
names, and the non-interactive git/gh settings (`GIT_TERMINAL_PROMPT=0`,
`GH_PROMPT_DISABLED`, `GH_NO_UPDATE_NOTIFIER`, `GCM_INTERACTIVE=never`) that
every repair receives, without widening directory grants. The shared GitHub
token the supervisor uses for its own polling is not passed to agents. A saved
plan mode is still preserved.

`scripts/sandbox.py` owns this launcher choice and every other sandbox detail
(typed launch prefixes, account environment, launcher detection). The sandbox is
external to the agent harness: agents run with their own permissions off inside
it, so a new harness only supplies its launch argv. The one exception is a Claude agent
started with `wt --permission-mode auto`, which runs in Claude's auto mode inside the
same sandbox; repairs, cron jobs and dashboard launches never pass it. The backend follows the
platform (`safehouse` on macOS, `bwrap` on Linux). Nothing in the environment
selects it, since an agent sets the environment of the launches it starts; the
tests set `sandbox.DEFAULT`.

On Linux the default Claude launcher is `scripts/babysit-bwrap` (bash 4.1 or
later), a bubblewrap wrapper taking Safehouse's `--add-dirs`, `--env-pass` and `--enable=docker,playwright`
options (and `--enable=gpg`, below), plus `--claude-config-dir`, `--codex-home` or `--agy-home`, before `--` and the command.
It mounts the system read-only, gives the agent an empty `$HOME`, and allows
writes only to `--add-dirs`, the one agent configuration directory it is given
(exported as `CLAUDE_CONFIG_DIR` or `CODEX_HOME`; Claude always gets an explicit
one, so its `.claude.json` lives inside it; a missing one is refused rather than
exported into the empty home) and `~/.cache/babysit-sandbox/<hash of the enabled
grants>`, a cache used only by sandboxed agents with those grants, whatever their
account or harness (`XDG_CACHE_HOME`, `UV_CACHE_DIR`, `PIP_CACHE_DIR`,
`npm_config_cache`, `PLAYWRIGHT_BROWSERS_PATH`). uv's tools go there too
(`UV_TOOL_DIR`, `UV_TOOL_BIN_DIR`), and so do the Pythons `uv python install`
fetches (`UV_PYTHON_INSTALL_DIR`, `uv-python`, with their executables in
`uv-tools-bin`): their defaults lie under the read-only `~/.local`, where `uvx` and
`uv python install` fail. The executables `uv tool install` links are not on
`PATH`; uv prints where they are. So does planemo's workspace
(`PLANEMO_GLOBAL_WORKSPACE`, `~/.planemo` by default), which holds its Galaxy mirror
and virtualenv; in the empty home each launch would clone Galaxy again. Housekeeping
removes it after 7 days without use, like other unknown cache entries. Planemo and
Galaxy share one conda there (`PLANEMO_CONDA_PREFIX` and `GALAXY_CONFIG_CONDA_PREFIX`,
`tool-conda`), whose tool environments are named after their requirements, so every
checkout testing the same tool reuses one; every conda takes its packages from one
package cache (`CONDA_PKGS_DIRS`, `conda-pkgs`), which hard-links them into each
environment, the scratch directories' included. Each set of grants that reaches
beyond the sandbox (`--enable=docker`) gets its own, so a launch with Docker never
runs downloads that a launch without it could have replaced. Host caches are
never writable: code planted there would run outside the sandbox.

The empty `$HOME` and `/tmp` are directories on disk, not a tmpfs, so what an agent
installs or unpacks there (conda, clones, `mkdtemp` workspaces) takes
disk space rather than the machine's memory. Each launch gets its own pair,
`~/.cache/babysit-sandbox/runs/<random>/home` and `.../tmp` (mode 0700), created
with `mkdir` just before bwrap starts. `mkdir` refuses an existing name, and no
sandbox can see or write `runs/`, which lies under the protected cache root, so both
always start empty: nothing an earlier agent left (shell startup files,
`.gitconfig`, `.ssh`, links) reaches a later one, and a resumed session starts with
an empty home as before. bwrap creates the mount points of the later binds and the
`--dir`, `--file` and `--symlink` entries as real files in them. The launch
`flock`s `runs/<random>/lock` and passes that descriptor to bwrap as `--sync-fd`,
which only the sandbox's pid 1 keeps open (the agent never has it), so the lock is
held while anything runs in the sandbox, however bwrap ends. A reaper started with
`setsid`, outside the sandbox and the terminal's signals, waits for the lock and then
removes the directory (after `chmod -R u+rwX`, since agents leave read-only
directories such as Go's module cache; neither step follows links). Every launch also
removes any other directory there whose lock is free, left by a reaper that was killed
or by a restart; a lock on `runs/.lock` keeps it from catching a directory whose launch
has not locked it yet. Nothing caps the disk an agent uses there beyond the
filesystem's free space; `runs/<random>/info`, beside what the sandbox sees, names the
launch's PID, working directory and configuration, so `du -sh
~/.cache/babysit-sandbox/runs/*/` shows which session holds what. The tmpfs mounts
left, none of them capped, are bwrap's `/dev` (with `/dev/shm`) and the per-sandbox
directories inside the agent configuration below.

What a harness runs from its configuration directory is bound read-only on top of
it in every launch, granted or not, so no agent leaves code there for the next
launch of the same account: for Claude `settings.json` (hooks, status line, helper
commands), `CLAUDE.md`, `agents`, `commands`, `hooks`, `output-styles`, `plugins`,
`rules`, `skills` and `workflows`; for Codex `config.toml`, `hooks.json`, `AGENTS.md`,
`AGENTS.override.md`, `packages`, `plugins`, `prompts`, `rules` and `skills`; for
agy its global rules `GEMINI.md` and `AGENTS.md`, the same two in `config`, what it
loads from `config` (`rules`, `skills`, `plugins`, `agents`, `workflows`,
`global_workflows`, their manifests `rules.json`, `skills.json`, `plugins.json`,
`agents.json` and `workflows.json`, and `hooks.json`, `config.json` and
`mcp_config.json`), `antigravity-cli/settings.json`, `antigravity-cli/hooks.json`,
`antigravity-cli/builtin` and `antigravity-cli/plugins`; the rest of `config` (projects,
sidecars) and of `antigravity-cli` (sign-in, conversations, caches) stays writable. A
missing one is first created empty (`{}` for JSON), since an agent could otherwise
create it for the next launch; a link there is refused, since binding it would
follow it outside the sandbox (copy a shared `settings.json` into each account
instead of linking it). Install plugins and skills, and change these settings,
outside the sandbox. When launching `codex` directly with its working directory
explicitly included in `--add-dirs`, the wrapper passes that exact directory as a
trusted project in a launch-only `-c` override. This avoids Codex's folder-trust
dialog trying to save to the read-only `config.toml`, including for linked
worktrees whose main repository has not been trusted. It does not persist trust
or trust sibling checkouts; other settings still need to be changed outside the
sandbox. Claude's `.claude.json` stays writable, since Claude rewrites
it constantly, and any agent of the account can add MCP servers to it: a launch
with `--enable=docker` and a Claude configuration must run `claude` itself, which
babysit-bwrap gives `--strict-mcp-config`, so it starts no MCP servers at all.
Each sandbox gets its own empty shell snapshot directory (Claude's
`shell-snapshots`, Codex's `shell_snapshots`, sourced before every command) and,
for Claude, its own empty `session-env` (the environment files its hooks write at
every session start, also sourced before every Bash command), an
`--add-dirs` grant that holds, equals or lies inside the configuration directory
is refused (it could move the directory, read-only entries and all), and a link
at the default account's `accounts` is refused. The wrapper
discovers nothing from its working directory or git, whose files the agent can
rewrite; babysit passes the worktree and its git common directory in `--add-dirs`
from its own records (the worktree `wt` created, the job `cwd` that the repair
just verified), and takes that common directory only when it registers the
worktree back. A main checkout whose `.git` is also the common directory of
other registered worktrees is refused (use a linked worktree): its agent could
swap that directory for a link just before another worktree's sandbox binds it.
Every writable path must be absolute and is resolved first; `/`, `$HOME` and its
ancestors, and anything equal to, inside or holding `~/.ssh`, `~/.gnupg`,
`~/.config/gh`, `~/.sentryclirc`, `~/.config/matrix-commander`, `~/.config/tack`, `~/.config/babysit-pr`, `~/.local/state/babysit-pr`,
`~/.local/bin`, the toolchains that also run outside (`~/.local/share/uv`,
`~/.local/share/claude`, `~/.nvm`, `~/.npm-global`), `~/.docker` (credential
helpers and CLI plugins), `~/.config/herdr` (its socket drives panes outside the
sandbox), the whole sandbox cache root, a shell or session startup file
(`.bashrc`, `.bashrc.d`, `.bash_aliases`, `.profile`, `.bash_profile`,
`.bash_login`, `.inputrc`, the zsh files, `~/.config/fish`, tmux's configuration,
`.pam_environment`, `~/.config/autostart`, `~/.config/environment.d`), a user
service definition (`~/.config/systemd`, `~/.local/share/systemd`,
`~/.local/share/dbus-1`) or git's user configuration (`.gitconfig`,
`~/.config/git`) are refused, as are newlines. The agent homes `~/.claude`,
`~/.codex` and `~/.gemini` are refused too, except as the matching configuration directory:
`--claude-config-dir` may be `~/.claude` itself or one of its
`accounts/<name>`, `--codex-home` may be `~/.codex`, and `--agy-home` must be
`~/.gemini`, since agy finds it through `$HOME` alone (nothing is exported for it,
and an agy sandbox gets no registration broker, since agy runs on no worker). When the default
account `~/.claude` is bound, its `accounts` directory is always covered by an
empty tmpfs, so that agent never reaches the named accounts nor plants a link
where they will be. babysit-bwrap also
refuses its own directory and, when it runs from a checkout's `scripts/`, that
checkout and its git common directory (read from the `.git` file or directory,
without running git there), since an agent writing either would change what the
next launch runs. Run babysit from a deployed checkout that agents never work in;
they can still work on babysit-pr in any other clone and its worktrees. Protected entries
are resolved whether or not they exist, through linked parents and dangling
dotfile links. Where bwrap has `--bind-fd` (bubblewrap 0.10.0 and later, detected
from `bwrap --help`), each writable directory is opened once after it is checked,
its descriptor must still resolve to the checked path, and bwrap binds that
descriptor, so a path swapped after the check cannot redirect the bind. Read-only binds (system, toolchains, `~/.config/gh`, `~/.sentryclirc`, `~/.config/matrix-commander`, `~/.config/tack`) follow the
writable ones, so none can be shadowed. It unshares PID, IPC and UTS
namespaces, dies with its parent, and clears the environment except `PATH`,
`HOME`, `TERM`, `LANG`, `USER`, the variables above and the `--env-pass` names.
It starts a new session (which blocks `TIOCSTI` terminal injection) unless stdin
is a terminal and `/proc/sys/dev/tty/legacy_tiocsti` reads `0`, so interactive
agents keep job control only where the kernel already blocks injection.
`--print-argv` prints the bwrap argv, NUL-separated, without running it. Typed
launches on Linux invoke the wrapper directly; there are no shell functions there
to rely on.

Only the selected agent's account is mounted. A Codex sandbox has no host Claude
login, even when `HOME`, the username and `/usr/bin/claude` match the host. Signing in
again on the host cannot change an existing mount namespace. The other CLI's command
name on the sandbox's `PATH` gives an isolation diagnostic instead of misleading
login advice. An explicit path nested inside a shell can bypass that diagnostic,
but still sees the same isolated HOME. This helper is guidance; authorization stays
with the launcher and broker. A host update requires a fresh sandbox launch to get
the helper and environment below.

agy is the exception: a Claude or Codex sandbox on a Linux machine where agy has run
(it has `~/.gemini`) gets that machine's agy and its sign-in, so the agent can ask agy
for a review or second opinion with `agy -p`. `~/.gemini` is bound writable as in agy's
own launch, with what agy runs code from (its settings, MCP configuration, skills and
plugins) read-only on top. `agy` on the sandbox's `PATH` is `scripts/sandbox-agy`, which
runs the real binary with `--dangerously-skip-permissions`: the sandbox is the boundary,
as it is for the agent itself. It never signs in: without
`~/.gemini/antigravity-cli/antigravity-oauth-token` it refuses, and asks for the user
to sign in once in a terminal on that machine, outside any sandbox (over `ssh -t` on a
worker). A sandbox sees that sign-in as soon as it exists. On a machine where agy has
never run, `agy` is the isolation diagnostic until a sandbox is started after the first
sign-in.

Save reports in `$BABYSIT_ARTIFACT_DIR`, created under the persistent sandbox cache
as `artifacts/`, or in an explicitly granted worktree. For example:

```sh
printf '%s\n' 'Review findings for COMMIT' > "$BABYSIT_ARTIFACT_DIR/review.txt"
printf '%s\n' "$BABYSIT_ARTIFACT_DIR/review.txt"
```

The printed absolute path also names the file on the worker host. In the sandbox,
`~/src/agent-artefacts/outbox` is a link to `$BABYSIT_ARTIFACT_DIR`, unless that
directory is explicitly granted. Other home paths are temporary.

Large runtime data that must outlive the session, such as workflow work directories,
reference data and test outputs, goes in `$BABYSIT_SCRATCH`. That is the scratch
directory of the checkout the launch works in, at
`<cache>/scratch/<sha256 of the checkout's path, first 16 hex digits>`. Workspaces
cleanup removes it with the checkout, and the worker's housekeeping removes it once the
checkout is gone. Data kept anywhere else in the cache is removed after 7 days without a
change, unless it is a known tool cache (see the worker setup's disk housekeeping).
Python environments go there too: Galaxy creates its virtualenv at
`$GALAXY_VIRTUAL_ENV`, `$BABYSIT_SCRATCH/galaxy-venv`; `uv venv`, `uv sync` and
`uv run` use `$UV_PROJECT_ENVIRONMENT`, `$BABYSIT_SCRATCH/venv`; and tox puts its
environments in `$TOX_WORK_DIR`, `$BABYSIT_SCRATCH/tox`, instead of the checkout's
`.tox`. Like the uv cache, these paths are inside the cache's bind, so uv hard-links
packages into them. A `.venv` or `.tox` in the checkout is a separate bind, so the link
fails with `EXDEV` and uv copies every file instead, about 1.2 to 1.6 GiB per Galaxy
environment. All uv projects in one checkout share `$UV_PROJECT_ENVIRONMENT`, and all
tox configurations share `$TOX_WORK_DIR`, which recreates an environment whose
configuration changed. Scratch, like the
rest of the cache, is separate for each set of grants: after Docker is turned on or off
for a checkout, a launch sees a new, empty scratch directory.
The artifact directory inherits the cache's agent configuration and grant separation:
another account or a launch with different grants cannot use it as a shared inbox.
Keep secrets out of reports and transcripts; hand another reviewer the repository's
exact commit/diff or an explicitly granted artifact path rather than copying account
stores or widening access to a private cache.

Provisioning a Linux worker (bubblewrap under AppArmor, rootless Docker, accounts)
is in [the worker setup checklist](worker-setup.md).

Known gaps of the Linux sandbox:

- The worktree's git directory, including its hooks and config, stays writable
  so the agent can commit. git run outside the sandbox in that checkout later
  (by you or by babysit) can execute what the agent left there.
- The network namespace is the host's: the agent reaches services on localhost
  and abstract Unix sockets, including an X11 display and a D-Bus session bus
  that listen on them, which can start programs outside the sandbox. Accepted
  for now; run the worker headless, without a desktop session for its user.
  Egress isolation is a later step.
- The rest of the agent configuration directory stays writable: `.claude.json`
  (MCP servers, which a granted launch ignores but an unsandboxed one starts),
  transcripts and auto-memory under `projects/`, and any script there that a
  read-only hook or status line command names. Hooks and commands must name
  files the sandbox cannot write (inside `hooks/`, or outside the account).
  Accepted: keep accounts used sandboxed separate from accounts used unsandboxed.
  Agents of one account can also write each other's transcripts and memory, so a
  launch with a grant trusts every agent of its account not to steer it through
  them.
- The git common directory of a repository is writable by every agent working in
  one of its worktrees, and its `config` and `hooks` run code in whichever
  sandbox runs git next (`core.hooksPath`, `core.fsmonitor`, filters, aliases,
  `gpg.program`). Enabling Docker for one worktree therefore trusts every agent
  sharing that clone. Making `hooks` read-only would not help: `config` must stay
  writable for `git branch`, `git push -u` and `git worktree add`, and alone can
  run anything, while read-only hooks would break `pre-commit install`. Give
  workspaces that need Docker a clone of their own.
- Sibling checkouts of a clone are hidden from a bwrap sandbox, whose `git worktree
prune` (also run by `git gc`) would drop every registration it finds no `.git`
  for. babysit-bwrap therefore puts an empty directory at each registered sibling's
  `.git` when it launches. A checkout created after the launch has none, so where
  agents run in bwrap every checkout babysit makes (`wt`, a scheduled agent task, a
  moved workspace) is added with `git worktree add --lock`: Git never prunes a locked
  worktree. Cleanup and a failed launch or move override that lock, which names
  babysit-pr as its reason, and no other; removing such a checkout by hand takes
  `git worktree remove -f -f`, or `git worktree unlock` first, and one whose directory
  was deleted keeps its registration, branch and path until then. A checkout added by hand
  after the launch stays exposed to an agent pruning in a long-lived sandbox, as does
  an unlocked registration recorded through a symbolic link, which Git only leaves
  after a tree is moved. Safehouse needs neither step: its grants keep `~/src`
  readable, so the siblings stay visible there.
- With a bwrap older than 0.10.0 writable directories are bound by path, so a
  process that can write a bound directory's parent could swap it for a link
  between the check and the bind. Refusing shared main checkouts closes the
  case babysit creates itself; extra `--add-dirs` grants whose parents another
  sandbox can write keep that race. Prefer bubblewrap 0.10.0 or later.
- `--enable=docker` refuses the system daemon's socket, which is root on the
  machine, and binds only `$XDG_RUNTIME_DIR/docker.sock`. Even a rootless daemon
  gives up the filesystem boundary (`docker run -v $HOME:/h` reaches every file
  of the user), so enabling Docker trusts the agent with them.
- `--enable=gpg` mounts a throwaway `~/.gnupg` (copies of `pubring.kbx` and
  `trustdb.gpg`, a `gpg.conf` with `no-autostart`) and, at the gpg-agent socket
  path, a per-launch proxy (`scripts/gpg_agent_proxy.py`) that passes on only the
  commands gpg signs with, so git signs through the agent; the private keys, any
  passphrase file, the agent's configuration and its real socket stay outside. The
  agent is still a signing oracle: while it runs, the sandboxed agent can have it
  sign arbitrary data with the unlocked key, not only its own commits, as on
  macOS. Signing is a grant: it keys its own sandbox cache, and a granted Claude
  gets `--strict-mcp-config`. Setup is in
  [the worker checklist](worker-setup.md#signing-with-a-gpg-subkey).
- The dashboard's Docker toggle is macOS-only for now: it inspects Seatbelt, and
  its restart looks for the launcher in the agent's parent process, which under
  babysit-bwrap is `bwrap` itself, so a restart fails closed.

`--claude-command` permits an explicit alternative argv prefix; those jobs keep
`dontAsk` unless separately configured. The `safehouse` permission setting is
accepted only with the verified launcher. Never pass bypass options to a raw
Claude executable as a workaround. Existing jobs store their launcher and need
a deliberate migration; changing the default does not silently rewrite them.

The helper checks the exact PR branch/SHA and clean worktree before launch. It
rejects another active registration for the same session/worktree/PR. Preserve
task scope in `--instructions`, including authorization for pushes, reruns,
responses, and rebases. The supervisor only reads GitHub; agents handle authorized
mutations. No real watch is started merely by installing/updating the skill.

### Host Git in agent checkouts

A sandboxed agent can write its worktree and the clone's git common directory, so the
repository config, hooks and `info/attributes` are the agent's. Every Git command the
supervisor, dashboard, cron jobs and `wt` run on the host in such a checkout goes
through `scripts/safe_git.py`. It disables hooks, fsmonitor, pagers, external diffs and
textconv, the repository's ssh/askpass/proxy programs and credential helpers, every
transport but https, ssh and local paths, and those too outside a fetch (so no
`git-remote-*` helper starts, whatever `protocol.*.allow` the repository sets, and no
command but a fetch reaches a remote), submodule recursion and status/diff looks into
submodules' working trees (a new commit checked out in one still counts), auto gc and
lazy fetches (`GIT_NO_LAZY_FETCH=1` whatever the environment says; on Git before 2.44,
which ignores it, every command lists the repository's config and overrides each
`protocol.*.allow` it sets). Filter drivers the repository itself defines are
blanked; a definition from the user's own config, such as Git LFS, is kept. Commands
that read files are refused when the repository sets Git LFS's extensions, custom transfer
agents or object store (`lfs.extension.*`, `lfs.customtransfer.*`,
`lfs.standalonetransferagent`, `lfs.storage`); its endpoints (`lfs.url`,
`remote.*.lfsurl`) are left alone, since no token or credential helper reaches them
outside a fetch, and filters never run in one.

A host fetch never follows a remote's URL, which the agent can rewrite to a private
local repository, another host or another GitHub repository the token reads: it names
`https://github.com/<owner>/<repo>.git` and explicit refs, and `safe_git` refuses any
other fetch, and any fetch while the repository's own config rewrites URLs
(`url.*.insteadOf`) or configures a remote named by a URL. The repository is a host-side
record: a cron job's repository, the one a dashboard launch is for (passed to `wt` as
`--github-repo`), or one a `wti`/`wtpr` URL names. Its base lands in the refs of the
remote that tracks that repository (`origin/<base>`, or `upstream/<base>` when origin is
a fork of it). Only those fetches get the GitHub token, through `gh auth git-credential`
alone (no other credential helper), with the repository's `remote.*.uploadpack`
replaced; a fetch with the token is refused when the repository's own config changes TLS
verification, CAs, proxies, name resolution or cookie files. Without such a record (`wt <branch>`,
`--with` clones, `wtpr <number>` without a URL), `wt` fetches the GitHub repository
origin's URL names. Typed in a terminal (stdin a TTY, no `--github-repo`, no
`BABYSIT_HOME`, which dashboard launches always set), that fetch gets the token, so the
user's own private repositories keep working. That leaves one gap: an agent that
rewrote origin to another private GitHub repository the token reads has it fetched,
into the common dir it reads, the next time the user runs `wt` in that clone. Any other
run (dashboard, cron, agents) fetches it without the token, so a redirected origin
reaches nothing private there and a private origin fails to fetch. An origin that is no
GitHub repository is never fetched, and the worktree starts from the local base. With
no base named and no recorded remote `HEAD`, `wt` asks `gh api repos/<repo>` for the
default branch only of a repository whose fetch would get the token, and checks the
reply, like a remote `HEAD` the agent may have planted, as a branch name; `git worktree
add` takes its positionals after `--end-of-options` either way. The user's own
URL rewrites still apply (to ssh, or a local mirror), so https, ssh and local paths stay
allowed during a fetch. System and global config stay trusted.

Config also depends on the worktree (`config.worktree`, `includeIf` on branch or git
dir), so new worktrees are added with `--no-checkout` and filled by a reset run inside
them (when that reset fails, the worktree and any branch just created for it are removed
again, so no later run reuses an empty checkout), and the dashboard removes a worktree with `--force` only after its own hardened
status there finds no changes or untracked files, as Git's check would
(approved blockers skip that check, as before). Git refuses any worktree holding a
submodule; the dashboard removes one when each checked-out submodule's own hardened
status is clean, with that submodule as its `--work-tree`, and no submodule Git
directory under the worktree's `modules` (deinitialized ones included) has a commit,
stash included, that none of its remote-tracking branches has. `safe_git` refuses either command
without those flags. Every command in a checkout with its own `.git` gets that checkout
as `--work-tree`, so a planted `core.worktree` or `core.bare` cannot send status, reset,
switch or that clean check to another directory.

The git common dir granted to an agent (Codex resume `--add-dir`, `wt --with`) and the
one `wtpr` checks provenance against come from the checkout's layout, never from
`rev-parse --git-common-dir`, which follows agent-written `commondir` files (so does the
directory babysit-bwrap binds for a Linux launch): a clone's
own `.git` directory, or the `.git/worktrees/<id>` a worktree's `.git` file names when
that entry registers the worktree back. Any other layout is refused, including a
worktree of a bare repository (`repo.git/worktrees/<id>`) and a `.git` that is a
symbolic link or whose common dir has its own `commondir` file. A watch records its common dir at registration
and a resume refuses one that has moved. `wtpr` refuses to write the clone's config
when `.git/config` is a symbolic link.

Still open: config the agent rewrites between the driver listing and the command it
guards, filter drivers in a submodule's own config for commands that do recurse,
and remote helpers for the allowed transports installed on PATH (`git-remote-https`)
during a fetch. Fetches
skip `FETCH_HEAD`, which Git would otherwise write through a planted symbolic link.

## Events and diagnostics

- Default polling: 120 seconds. Five consecutive poll errors block with backoff.
- Review cursors and pending feedback commit together so crashes/queue delays
  cannot consume unseen comments. Pending reviews remain ignored; upstream author
  filtering still applies (trusted collaborators and Codex bots).
- CI signatures include SHA, failure identities, and rerun attempts. Unchanged
  acknowledged failures do not repeatedly wake agents. All wakes share a total
  repair budget, including subsequent SHAs. At most one rerun per repair wake.
- CI green is a local milestone; monitoring continues until closure/stop/blocker.
  Zero checks is not reported as green.
- `status` returns state; `supervisor.log` records transitions. `daemon.json` holds
  daemon settings. Per-attempt files under `runs/ATTEMPT/`: `agent.log`,
  `guardian.log`, `prompt.txt`, `reply.json`, `result.json`. `queue.sqlite` is durable
  state. These may contain private content and are created with private modes.
- The dashboard notes each request slower than a second on its standard error, with the
  time it took and the CPU time of its own; little CPU means that it waited.
- Pages ask for polled answers as what changed since the one they hold (`X-Babysit-Base`),
  and follow them over one event stream, `GET /api/events`, instead of asking again. Both
  are optional: a request without the header is answered whole.
- No desktop/chat notifications or automatic log pruning are configured.

## Upstream provenance

Watcher, tests, and reference notes imported from
[`openai/codex` at 02a8f038b87ad34d4a1dc5058eda26972ed7aa6c](https://github.com/openai/codex/tree/02a8f038b87ad34d4a1dc5058eda26972ed7aa6c/.codex/skills/babysit-pr).
Local additions: shared supervisor, transactional snapshot collection, bounded gh
calls, failed/pending check exit-code handling, and event identity fields.

## Feedback approval and cleanup readiness

PR comments, inline review comments, and published reviews are collected with
existing author filters, then queued for human inspection. They do not themselves
wake an agent. In the dashboard, **Needs attention** includes pending feedback;
read it and click **Handle feedback** while the watch is watching. Approval is
bound to the displayed batch content. A stale batch is rejected; new or edited
comments need fresh approval. One click permits one bounded attempt, consuming
the ordinary repair budget. A failed attempt needs another approval after the
watch is deliberately released. Cancellation and pause keep their normal behavior.

CI repairs continue automatically, but their prompts contain only feedback
explicitly approved for that attempt. The gate does not eliminate injection
risk from approved comments, CI logs, repository files, or old conversation
history; existing sandbox and tool grants still bound the agent's capabilities.
Do not use an agent to click its own approval button.

Merge/closure comes from structured GitHub PR fields. It marks the watch closed
and **Ready for cleanup**, without fetching comments or CI and without launching
an agent. Watches that are not polled for CI (blocked, paused, or awaiting release) have
their PR state checked every 10 minutes, and on restart. A merge or close ends them the
same way; running and actively watched PRs are left to their own observation. Dashboard
**Needs attention** includes these ended watches. This means
PR monitoring is finished, not that local files have been checked for safe removal.
No session, pane, branch, worktree, or historical watch is automatically deleted.
Branch-only watches have no PR closure event; register a PR watch when appropriate.

## Worker machines

`--home/machines.json` registers other machines. Agent cron jobs placed on a worker run
there (see the Cron jobs section of the README); every other command still runs on
this machine. Paths a worker reports are refused if they hold a control character, and
so is any line a multiplexer is asked to type, here or there: in a terminal those are
keystrokes, whatever the quoting. A worker's job checkout must be a linked worktree of
the job's clone, outside its `.git`, so an agent cannot point the paths its sandbox is
given at a repository of its own.
`scripts/machines.py` loads and validates it; a malformed file is an error, a
missing one means local only.

### Watches on workers

A watch on a worker lives on this machine (the controller) like any other, with
`machine` set. `register --machine ID` reads everything about it on that worker, never
at a same-named path here: the checkout (probe op `worktree`: its top, branch, head,
changes and Git common dir) and the session (probe op `session_info`, which checks the
worker's rollout or Claude transcript as `register` checks its own, and records the
worker's account directory). The PR is named (`--pr URL`, or a number with `--repo`,
or `--branch`); `--pr auto` would need the worker's checkout. The checkout must be a
clean linked worktree under the worker's `<src>/worktrees` (resolved there), never a
main clone, whose `.git` other tasks share. Session ids are normalised before they are
compared. Once the worker's own checks pass, any failure to resolve the PR, a closed PR
or one whose branch and head the checkout does not match is reported only as "PR not
found or not watchable from this worker", so registrations cannot probe what this
machine's GitHub token can see. A worker watch's
launcher is that worker's own babysit-bwrap (`<babysit_root>/scripts/babysit-bwrap`,
`~` meaning the worker's home, with `--enable=gpg` when the machine has the `gpg`
label); `--codex-command`/`--claude-command` are refused, so a registration never
chooses what runs outside the sandbox there. Only Linux workers take watches.

Repairs run on the worker (see the guardian notes under Controls): the guardian
checks that the worker deploys this machine's babysit-pr commit (probe op `version`;
otherwise the watch is blocked with the command to update it), checks the PR and the
worker checkout as for a local repair, stages a spec (the session, account, timeout,
expected branch and head, and the prompt) in
`~/.local/state/babysit-pr/repair-specs/` there with `machines.put_file`, and runs the
worker half from the worker's deployed copy. That half never opens a queue: it
refuses a spec from anywhere else and a run folder that already exists (a spec runs
once), checks the checkout again with that machine's hardened Git, builds the agent's
environment with the worker's own Claude account directory, and runs the agent in its
own process group inside the worker's babysit-bwrap (`--enable=gpg` with the machine's
`gpg` label), keeping `~/.local/state/babysit-pr/runs/<attempt>/` (`agent.log`,
`prompt.txt`, `reply.json`, `result.json`, `pid`) there. Codex gets its output schema
and writes its reply in `~/.cache/babysit-repairs/<attempt>/`, the one extra folder its
sandbox is given (the run folder lies under the protected state directory, and an agent
able to write it could forge `result.json` or `pid`); the worker half copies the reply
out, as a regular file read with a size limit, and removes the folder. Its output streams back into
the guardian's `agent.log`, so a Claude result is read as for a local repair; a
Codex `reply.json` is fetched by a separate `_repair_status` call after the run. The
prompt names the agent's own copy of the skill. The session's lease is the
controller's (`session_locks`, keyed by machine).

A pane-bound watch on a worker (its pane captured through `herdr --machine`) gets the
worker half's command line typed into that pane, once, by the guardian here. In the
pane there is no lifeline: the worker half first checks, with the worker's own herdr,
that it runs in the bound terminal's foreground, then runs the agent in view, bounded
by the repair timeout, and parses a Claude result itself. The guardian polls
`_repair_status` every 5 s until the timeout plus 60 s, then copies the last MB of the
worker's `agent.log`; no result by then leaves the session held as for a lost worker.
A stop request, even one that lands while the line is being typed, asks the worker to
cancel (`_repair_cancel`), and leaves the session held when it cannot confirm the agent
stopped. A cancel of a run that has not started takes its run folder (exclusive
`mkdir`, result "Cancelled before start"), so a line that runs late fails at its own
exclusive `mkdir` instead of starting a second agent on the session; clearing an
orphan tombstone for a run that never started cancels it the same way first.

On a worker, `register` forwards to the controller's dashboard instead of keeping a
watch of its own, which would act where nobody looks. A worker is one with
`~/.config/babysit-pr/worker.json` (written by `provision_worker.sh --user-step`) or
with `BABYSIT_WORKER` set. A launch sets it for the `wt` it runs, not for the agent's
pane, whose shell herdr's server starts; inside babysit-bwrap, where `$HOME` is empty,
the wrapper sets `BABYSIT_WORKER=1` whenever the host has that file. The worker resolves
`--pr auto` with its own `gh` in its checkout. Outside a sandbox it then POSTs the
registration to `<controller>/api/worker/register` with `Authorization: Bearer
<token>`, both from `worker.json` (`provision_worker.sh --controller`); it follows no
redirect and uses no proxy from the environment, so the token goes only to that URL.
Without a controller and token there, `register` refuses.

Inside babysit-bwrap the sandbox never sees `worker.json`. For each launch with an
agent configuration on a worker, the wrapper starts a registration broker
(`scripts/worker_broker.py`) outside the sandbox, with the gpg proxy's lifecycle (a
private directory under `$XDG_RUNTIME_DIR`, its own session, gone with bwrap), binds
its socket in and names it last in `BABYSIT_REGISTER_SOCKET`. `register` inside sends
the request there. The broker forwards only requests for the launch's agent whose
`cwd` is one of the launch's granted directories and whose session's transcript, once
resolved, lies exactly in the launch's own store (`--claude-config-dir`'s
`projects/<project>/<id>.jsonl`, under `--codex-home`'s `sessions/`), so no link leads
to another account's. It tells the controller to check exactly that transcript and
passes the configuration directory, which the controller's probe checks again on the
path it opens (a link swapped in meanwhile is refused); no Claude account is passed,
so the account is where the transcript lies. One request is forwarded at a time, at
most one every 20 s per launch, with at most 4 connections open and 30 s to send a
request.
The wrapper also shows the deployed babysit-pr read-only inside on a worker, so the
skill and `pr_supervisor.py` are at `<babysit_root>` for sandboxed agents. The skill sync
never copies babysit-pr itself, so before each launch the wrapper links `<babysit_root>` as
`skills/babysit-pr` in the launch's Claude or Codex configuration, which makes
`/babysit-pr` and `$babysit-pr` resolve there. The skills it ships in `skills/` are linked
beside it, for agy too (`config/skills`). `handoff` on
a worker goes the same way (`action: handoff` in a broker request; registrations carry
no `action`, as brokers started before handoff expect; at most one of each action every
20 s per launch): it sends the watch ID, pane and timeout with both conversations it
may run in (`CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`) and its worktree. The broker
keeps only its launch's agent's session, checks it and the worktree like a
registration's, and adds the transcript it found. The controller's
`/api/worker/handoff` schedules the handoff only for a watch registered on the token's
machine with that worktree and its agent's session, whose transcript is exactly the
broker's, from the watch's bound pane (terminal and shell; a watch registered without
its pane is not handed off from a worker), and answers every mismatch
of watch the same way. At most 4 handoffs per worker run at once. It then runs the
detached handoff itself, as for a local watch: the agent is followed through `herdr
--machine` every 4 s (its screen gets 30 s to settle), its transcript's turn and
fingerprint are read together through one probe op (`turn_state`), and worker paths are
compared as strings. Codex gets its one Ctrl-D; Claude gets a typed `/exit`, since its
second Ctrl-D would have to come sooner than the checks before it can read the worker,
and Enter only once its composer holds exactly `/exit`; otherwise the `/exit` typed
here is taken back with backspaces when the composer shows it at its end, and no key is
sent to anything else (a dialog, say). The exit is confirmed once only
the pane's shell is in its foreground, herdr no longer sees an agent there, and the
worker no longer runs the agent's command line at its pid (probe op `alive`, given
the SHA-256 of its NUL-joined arguments, which may hold a whole brief, and reading them
from /proc or macOS's kernel rather than `ps`), so a
stopped or backgrounded agent has not exited. Failures to start on the controller reach
the worker without this machine's paths. A local `handoff` refuses a worker's watch,
and a worker's refuses a local one.

`wt` inside a worker's sandbox starts a sub-task the same way (`action: launch`, see
Sub-tasks from a sandbox below): exactly `wt`'s launch fields (`LAUNCH_FIELDS`: repo,
base, new branch name, agent, model, effort, Claude account, brief, Docker, exit when
done, permission mode, machine) under `launch`, and both conversations it may run in
under `sessions`. The broker keeps its launch's agent's session, checked as a handoff's,
and adds, as the sub-task's parent, what the sandbox cannot forge: the launch's working
directory (babysit-bwrap passes its own `pwd -P` as `--cwd`), its agent and
configuration directory, the transcript it found, and whether the launch was granted
Docker (`--granted`, babysit-bwrap's `--enable`
grants). At most one launch every 20 s per sandbox; the answer waits for the task to
start. A launch whose broker was not given `--cwd` starts nothing.

The dashboard's `/api/worker/register`, `/api/worker/handoff` and `/api/worker/launch` take only that: the Host must be one the
dashboard accepts (`--allow-host`, for the tailnet name), and a request carrying
`Origin` or `Sec-Fetch-Site` (a browser) is refused. They are all a worker with
`tailnet_ip` may reach: the dashboard refuses it every other route (see the tailnet
dashboard section). The token decides the machine; the
body is exactly the registration fields (PR, repo, CI repo or branch, absolute `cwd`,
session UUID, agent, Claude account, pane or none, rollout, instructions, continuation,
poll interval, budget and timeout), checked by type, form and length, with no control
characters (the instructions may span lines); a handoff's body is exactly the watch
ID, pane, timeout (at most an hour), a session or none per agent, absolute `cwd` and
transcript or none; a launch's is exactly `launch` (checked by `Workspaces.subtask`) and
`parent`: absolute `cwd`, configuration directory and transcript, session UUID, agent,
Docker as a boolean. For
a launch the worktree is the parent's directory. One request per machine runs at a time per worktree, at most 6 a
minute per machine and worktree and 30 a minute per machine (a failed one costs 2
more, so repeated failures back off; answered 429), so one sandbox cannot hold up the
others; at most 256 worktree buckets are kept, a new one refused while that many are
still refilling; and a worker watch is polled no more often than every 30 s. With a machine's
optional `tailnet_ip` in `machines.json` (one address, or a list of up to four, such as
its IPv4 and IPv6 ones), a registration is refused unless `X-Forwarded-For` is exactly
one of them: `tailscale serve` sets it to the address the
request came from, replacing any the client sent. A process on this machine that
reaches the dashboard directly could still send that header, but it needs the token
too. `pr_supervisor.py worker-token ID` issues a machine's token: 32 random bytes,
printed once into a pipe (never to a terminal), and stored on the controller only as
its SHA-256 in `--home/worker-tokens.json` (mode 600), not in `machines.json`, which
may be shared. Issuing again replaces it; `--revoke` removes it; a disabled or
unregistered machine's token is refused. Tokens are compared in constant time against
every entry.

Residual: a sandboxed agent can register watches only for sessions in its own
configuration directory, recorded in its own checkout, with instructions of its
choosing (as it could ask its user to). Its configuration directory is shared with
every other launch of the same Claude account or Codex home, which can read and write
those sessions: an agent can register (squat) a session another launch of that account
recorded in this worktree, or plant one, and a repair then resumes that conversation
here. That gives it no access the account and its worktree do not already have. Anything
running unsandboxed as the worker user can read `worker.json` and register any linked
worktree and session there; a later release turns that into repairs of the session, in
that worktree's sandbox. Neither can name another machine or choose a launcher. A
worker watch awaiting release shows its machine, worktree and session id in the
dashboard and its attention item: release only the session you handed off. Revoke a
lost worker's token with `worker-token ID --revoke`. Record every worker's
`tailnet_ip`: without it, any process there, a sandboxed agent included (the sandbox
shares the network), can use the rest of the dashboard through the tailnet, from
launching and typing into agents to saving and running cron jobs unsandboxed on the
controller, and read every transcript and diff.

### Snoozes from a sandbox

`wt snooze` (README, Snoozed conversations) goes the same way: `action: snooze` in a broker
request, with `when`, `note` and the conversations it may run in, to the controller's
`/api/worker/snooze`. The broker adds the `parent` it sends with a launch, so an agent
snoozes only its own conversation, and the controller looks that session up in the
worker's herdr for its workspace and checkout. Outside a worker's sandbox it is `POST
/api/snooze` on this machine's dashboard, with the `parent` the command claims. `POST
/api/snooze-change` (`{"id", "action": "until" | "end", "until"}`) is the Scheduled tab's.
While any snooze lasts, each feed also reads the Agents tab's roster, which lists every
enabled machine's agents in the background.

### Sub-tasks from a sandbox

`wt` inside an agent's sandbox cannot make worktrees (other clones' Git directories and
herdr's socket are outside it), so it hands a new task to the controller instead
(README, `wt`). Inside a worker's babysit-bwrap (it names `BABYSIT_REGISTER_SOCKET`) the
request goes through the launch's broker to `/api/worker/launch`, above. Inside a
macOS Seatbelt sandbox (Safehouse; `wt` asks libsandbox about itself) that cannot write
`~/src/<repo>/.git` it goes to this machine's dashboard as `POST /api/workspace-subtask` (the usual Host, Origin and
`X-Babysit-Action` guard) with the same `launch` and a `parent` the run claims: its
directory, its conversation (`CLAUDE_CODE_SESSION_ID` or `CODEX_THREAD_ID`, without
which it asks for nothing), its agent's configuration directory (`CLAUDE_CONFIG_DIR` or
`~/.claude`, `CODEX_HOME` or `~/.codex`) and whether Seatbelt lets it use Docker's
sockets. With a grant for the clone, `wt` works in
Safehouse as it always has, outside these rules. Runs the dashboard makes (any dashboard
option) never take this path.

Both end in `Workspaces.subtask`, which records the parent on the operation with its
lineage (shown as "Started by …" in its dialog and on its Workspaces row) and starts a
New task only when:

- the fields are exactly the launch fields, of their types, without control characters
  outside the brief; New task then checks them as for a person;
- it runs the parent's agent and, for Claude, the parent's account, named by the
  parent's configuration directory (`.claude` is `default`, `.claude/accounts/<name>`
  that name; filled in when the request names none). A Codex sub-task uses its machine's
  own Codex home;
- Docker is asked for only by a parent that has it;
- it lies at most 2 levels below the launch that started its lineage (a parent running
  in a sub-task's checkout continues that sub-task's lineage), the lineage started fewer
  than 6 sub-tasks in the last hour, and launches on the parent's machine fewer than 24
  (answered 429 from a worker);
- placement (Auto, sticking to the parent's machine, or the machine named) lands on a
  machine Auto would use now. A worker's parent never gets this machine, whose own
  agents' sandboxes reach the dashboard and herdr: named, it is refused, and Auto that
  finds no worker that could take it answers "No worker can take this sub-task now";
- that machine has room: it is not full, its load is known, it is not this machine past
  its capacity (which a person's launch still gets), and it runs fewer than 4 working
  sub-task agents: launches under way, and earlier sub-tasks whose checkout herdr lists
  with a working or blocked agent (an idle one left open does not count; sub-task
  operations are kept a week). Otherwise the sub-task is recorded as waiting for room
  (below), checked as if placed on the machine named, else the parent's;
- on this machine it runs in the repository's clone (`<src>/<name>` if it is one, else
  the first listed), and a repository with no clone here is cloned first as New task
  clones one, into `<src>/<name>` or `<src>/<owner>--<name>`; with both taken it is
  refused. Only a parent on this machine lands here, and any process here reaches New
  task's own clone anyway (see the residual below). A worker uses its own clone,
  creating it when missing as for New task.

A sub-task always runs sandboxed: New task has no other launch, here or on a worker.
Ordinary sub-tasks retain the same-agent/account rule. A worker's broker supports a
narrow exception through `--review`, for either Codex to Claude or Claude to Codex:

```sh
wt --review --claude --claude-account default -r OWNER/REPO \
  -F /path/to/review-brief.md FULL_COMMIT_SHA REVIEW_BRANCH
```

Install the same updated babysit-pr version on the controller and worker, and start
a fresh worker sandbox: an already running broker retains its old request protocol.
This does not require copying a launch command into a host terminal. The agent
submits the request and the user approves it in the dashboard.

Use `--codex` for a Codex reviewer. Claude defaults explicitly to `default`, never
the controller's active account; named accounts are resolved on the selected worker.
Codex uses that worker's configured `CODEX_HOME`, else `~/.codex`; arbitrary account
paths cannot be supplied. Auto pins the parent worker, and an explicit `--machine`
can choose another eligible Linux worker. Reviewers require Linux babysit-bwrap
so only their selected provider/account configuration is mounted. The full 40-character
commit must already exist in its clone, including local unpushed commits on the parent worker. The new review
checkout starts at that exact commit without fetching a moving branch tip.

This records a request with status `approval`, not a launch or an authorization claim.
The **Scheduled** tab displays the complete brief and launch fields, plus the broker's
parent lineage. A signed-in user must approve that stored request. The approval
endpoint accepts only its ID, requires an authenticated session or admin key with
access to that endpoint even in report mode, and rejects worker/launch keys.
With dashboard auth off, approval is unavailable until sign-in is configured.
Unapproved requests expire after the normal waiting interval or can be cancelled.
A brief claiming user permission has no authority; repeating it does not bypass approval.

Approval is consumed once, recorded with the request and approving identity, and
enters the existing constrained sub-task launcher. Docker still requires the parent's
grant; placement, rate, depth and capacity constraints still apply. An approved launch
may wait for room and resumes with the same stored request. It creates a separate
sandbox mounting only its selected provider configuration, never private account
caches from the asking sandbox. A provider auth-status check on the selected worker
refuses missing executables or unauthenticated accounts before launch; it does not
provision a login or copy credentials. A provisioned account can still fail later if
its credentials expire or the provider is unreachable.

The brief should identify the exact commit, review scope and output path and any
restrictions on edits or posting. Save results under the reviewer's
`BABYSIT_ARTIFACT_DIR` or a granted worktree; private sandbox caches are separate.
Verify the resulting provider/account and receipt of the brief. A ready workspace is
not a completed review. Direct execution of another provider binary can be possible,
but does not gain its authentication in the current isolated HOME. Logging in on the
host cannot alter the mounts of an existing sandbox.

A launch waiting for room is an operation with status `waiting` and `wait_until`;
the `waiting` table keeps what starts it again: the Handle or New task request (and a
sub-task's parent and lineage, which already counted towards its rates). The scheduler
loop places waiting launches again every 15 s, longest waiting first, through the same
checks; with room it starts the same operation (its id and creation time kept, so a
scheduled task's exit watch follows it), and without it updates the reason. Starting,
cancelling (`POST /api/waiting-cancel` with the operation's key) and failing compare and
swap on the waiting operation, so a cancelled launch never starts. One that waited 6
hours, or whose request no longer passes, fails with the reason; a Handle waits until
its item's list has loaded since the dashboard started. `/api/scheduled-tasks` lists
them under `waiting`. `wt` reports a waiting launch and returns without following it.

A worker's request is answered once the operation is recorded and the worker's request
limits are released, after waiting up to 240 s for the launch (not for room); it gets
the operation without its log. From then on nothing is a refusal: an operation that cannot be read is
answered as uncertain, and a 5xx from the controller or a proxy, or a timeout, reaches
`wt` as "may have started; do not start it again", as does "still launching". From
Safehouse `wt` follows the operation through `/api/workspaces`.

Residual, on a worker: a sandboxed agent can now start sandboxed agents of its own agent
and account, up to those limits, with briefs, branches and models of its choosing, in
any repository cloned on a worker placement may use, including workers its own launch
does not run on, and with Docker when its own launch has it. Each runs as a New task
would, with its own grants, so it gets no access a person's New task with that brief
would not; but it is code of the agent's choosing in another sandbox. It cannot start
an unsandboxed agent, choose a launcher, command or working directory outside New
task's, add `--with` clones, reach this machine, name the machine it asks from, or ask
for another launch (the directory is babysit-bwrap's, the session must be in its own
store). Anything unsandboxed as the worker user can read `worker.json` and claim any
parent. These limits hold only for requests that come through the broker: a worker
sandbox that reaches the dashboard's other actions over the tailnet directly is not held
to them until the worker fence of #130 (which keeps worker machines off the dashboard's
local actions) is in place.

Residual, on this machine: the parent a run inside Safehouse names cannot be checked.
Safehouse leaves the network open, and this user's Safehouse grants (`safe.env`) make
the state home and herdr's configuration and socket writable, so any sandboxed agent
here can already reach every dashboard action (`/api/workspace-new`,
a cron job outside its sandbox) and type into unsandboxed panes; nothing at the
dashboard can tell it from the person. The sub-task rules here only hold for `wt`'s own
requests: they keep a well-behaved agent's sub-tasks sandboxed, counted and labelled,
not a hostile one.

Watches record `machine` (null for this machine), and a worktree path is a
duplicate only on the same machine. The dashboard reads the diff and
transcripts of a workspace ID qualified as `ID/w1` on that machine (see the
workspaces reference), refuses every other action on it, and refuses views of
watches recorded on another machine.

```json
{
  "version": 1,
  "machines": [
    {
      "id": "mini",
      "label": "Mac mini",
      "ssh": "mini.tail1234.ts.net",
      "os": "darwin",
      "src": "~/src",
      "babysit_root": "~/src/babysit-pr",
      "python": "python3",
      "max_agents": 4,
      "labels": ["docker"],
      "enabled": true
    }
  ],
  "repos": { "owner/repo": { "requires": ["docker"], "prefer": "mini" } },
  "docker": { "prefer": "mini" }
}
```

`id` (lowercase, at most 24 characters, not `local`) is the stable key; `label`
is the herdr machine label passed as `herdr --machine=<label>` (labels cannot start with `-`). `id`, `label`, `ssh` and
`os` (`darwin` or `linux`) are required. Paths are remote: absolute or under `~`.
`max_agents` is 1–64, and unknown keys are rejected. `auto` (default `false`) lets Auto
place launches there; without it the worker only runs what is sent to it by name, and
setting it back to `false` takes effect on the next launch. `collie_url`, optional, is that
machine's own Collie (an `http` or `https` URL with a host): its workspaces link
`<collie_url>/space/<id>`. `collie_host`, optional, is the machine's name in a Collie
crew this machine leads (`collie crew add <ssh>`, then `collie crew status`): its
workspaces open through this machine's Collie, or the lead `collie_url` names, as
`<lead>/space/<id>?h=<collie_host>`. With neither, a worker's workspaces link no Collie
at all, since this machine's Collie cannot open them.
Ids, labels and `ssh` targets must be unique, though two spellings of one host
(`user@host` and `host`) are not detected. The top-level `docker`, optional, is
`{"prefer": "<id>"}`: a registered machine, where Auto sends launches that use Docker
(see below). One that lacks the `docker` label, is disabled or is not used by Auto
keeps the registry valid; Auto passes it over and its reason says why.
Disabled machines stay valid for records already pinned to them.
`skills`, optional, lists personal skills the worker keeps in sync with this machine's
(see Skills on workers): up to 64 unique folder names (letters, digits, `.`, `_`, `-`,
not starting with `.` or `-`), never `synced` (claude.ai's own bucket) or `babysit-pr`
(the worker's deployed copy provides it). Without the key the worker's skills are left alone; an empty
list removes the copies an earlier sync installed.
`home_files`, optional, lists files below the worker's home kept the same as this
user's chezmoi source (see Home files on workers): up to 64 unique paths, each exactly
`.claude/CLAUDE.md`, exactly `.codex/AGENTS.md`, exactly `.gemini/GEMINI.md`, or `.local/bin/<name>` with a name of
letters, digits, `.`, `_` and `-` (not starting with `.`, `_` or `-`, at most 64
characters); any other path is refused with the entry named, and two entries differing
only in case are refused. Helper names that would shadow a tool are reserved, in any
case: `claude codex git gh bash sh zsh fish env sudo ssh python python3 node npm npx uv
uvx bwrap docker herdr herdr-core hc babysit-bwrap`. Without the key the worker's files are left alone; an empty
list removes the copies an earlier sync installed.

Remote commands use `ssh` with `BatchMode`, a 5 s connect timeout, agent and port
forwarding off whatever the ssh config says, and a shared
master connection whose socket lives in `--home/ssh/` (or a short temporary
directory when that path is too long), with at most four concurrent commands
per ssh target in one process. They run with the worker's own environment and
credentials, under `sh -c`, so the worker's login shell need not be POSIX: it
sees only octal escapes that `sh` decodes, and no controller stdin.
A timeout kills only the local ssh client; the remote process may keep running,
so long-running remote work needs its own lifeline.
The dashboard also sends herdr commands that only read (lists, panes and their screens)
over that master connection, as a plain `herdr` on the worker, instead of `herdr
--machine`, which connects anew for each. That needs `herdr machine list` to name the
same ssh target with the `default` session. When it does not, when all four channels are
busy, when the command has less than 15 s in all, or for a minute after the connection
failed or took over 5 s, `herdr --machine` is used. Commands that act, such as typing in a pane, always use it.

With a registry, the dashboard's launch dialogs (Handle, Create, New task, batch
review) offer a Machine select, and the Workspaces heading shows each machine's
health and load from `herdr --machine=<label> workspace list`, cached for 15 s and
refreshed in the background so no request waits on a worker. Auto only considers a
worker registered with `"auto": true`; any worker can still be chosen by name. Either
way the worker is checked against the launch (disabled, unreachable, missing `labels`
such as `docker`, `safehouse`/`bwrap` for the sandbox, `claude-account:<name>`, or a
repo's `requires`; a launch kind workers cannot start yet, listed below) and recorded on
the operation or scheduled task. A `placement_state` probe lists the clones directly under
each worker's `src` with their remotes and worktrees. It runs in the background when a
placement or the machines' loads are asked for and the last list is over 5 minutes old;
a failed refresh keeps the last list, and one older than 10 minutes counts as unknown, so
after a quiet spell the first launch places as if no worker had a clone. A worker whose load has not come back yet, or whose refresh has not finished
for 30 s, shows "checking…" and is left out of Auto. Auto ranks the machines that can
take a launch by stickiness first: a prior workspace for the same target, then a clone of
its repository, on every machine. New tasks and cron jobs always count this machine's
clone, and pull request and issue work count it when this machine has one. A worker
counts the clone its launches use (`<src>/<repo name>`, with the repository among its
remotes), so a repository cloned only here stays here until it is full, one cloned only
on a worker goes there, and one cloned on both goes to the repo's `prefer`, else to the
machine with the lower share of its capacity in use (this one on a tie). Sub-tasks and
moves do not count workers' clones. For Handle
on a pull request, a worker with a checkout at the pull request's head commit, tracking
its head branch (or on that branch with the head repository among the clone's remotes),
counts as a prior workspace there; Handle still starts a fresh checkout beside it, and
any machine can still be chosen by name. A launch that uses Docker is the exception:
with `"docker": {"prefer": "<id>"}` it goes to that worker ahead of a clone here ("auto:
Docker prefers <label>"), so Docker runs on the worker rather than on this machine. Only
a prior workspace, a pin (Handle on a verified checkout) or a machine chosen by name
beats it. The preferred worker must be registered with `"auto": true`, since `auto:
false` promises that it runs only what is sent to it by name; one that cannot take the
launch (not used by Auto, full, unreachable, checking, a kind it cannot start) leaves
it to the usual ranking, and the reason says why ("…; <label>: full (6/6)"). Placement
does not require a clone on the worker: task and pull request launches clone a missing
repository when they start. Cron jobs still require an existing clone, so Auto
leaves a worker without it out for a cron job ("no clone of owner/name"; chosen by name
it is only noted, since the list may be minutes old, and the run checks the clone), and
one whose clones are not listed yet shows "checking…".
Then come the repo's `prefer`, then load:
agents plus launches placed but not yet listed, over the machine's capacity. This
machine's capacity is **Agents on this machine** in Settings (default 20, shown once
workers are registered): at that many agents Auto prefers a worker, and comes back here
when no worker can take the launch. Until this machine's first workspace scan after a
restart, its free slots read "still counting agents". Chosen by name, a full machine,
or one not checked yet, has a launch from a dialog or `wt --machine` wait for room
there (below); a scheduled launch's choice is only noted when it is scheduled, and
it waits when it starts. A cron job's run is only noted. Placing a launch, as
opposed to previewing it, first waits up to 7 s for the load refreshes it starts:
a worker's load is refreshed only when something asks for it, so without the wait a
launch after a quiet spell would find every worker still "checking…". A cron
job outside its sandbox never runs on a worker. The preview uses the same stickiness, the
dialog's issue, other-repository and sandbox choices, and workers' clones, but cannot see
a Handle's verified checkout, which pins the launch to this machine or, on a worker, ranks
that worker first.

A launch placed on a worker (Handle or Create on a pull request, a new task, from the
dialog or from `wt --machine` on this machine, batch review, a scheduled launch) starts
there. Until repairs run on workers, only work that never needs them goes there: pull
request reviews, new tasks on a branch, including tasks with other clones (`--with`),
and new tasks in an existing directory of the worker (below).
Issues, Sentry issues and new tasks that file an issue are refused with the reason.
The launch first compares the worker's deployed
babysit-pr commit (`git rev-parse HEAD` in its `babysit_root`) with this machine's and
refuses a mismatch, naming the `provision_worker.sh --user-step --sha <sha>` that fixes
it, then syncs the worker's skills when it has `skills` (see Skills on workers) and its
instructions and helpers when it has `home_files` (see Home files on workers). For a Linux worker whose `babysit_root` is the copy that script deploys
(`~/.local/share/babysit-pr/app`), the refusal also offers **Update <worker>**: the
dashboard runs that user step, from this machine's commit, over the worker's ssh
(`/api/worker-update`, one update per worker at a time), then reads the worker's commit
back; a checkout the script left alone (local changes) is reported with its output. Start
the task again once it reports the new commit. It works in the worker's clone
`<src>/<repo name>`, which must name the repository in a remote. If that path is missing,
the probe clones `https://github.com/<owner>/<repo>.git` with the worker's own GitHub
login before starting the task. This also applies to each missing `--with` clone.
An existing destination belonging to another repository is refused. Clones are staged
beside the destination, with hooks, filters and submodule recursion disabled; a failed
clone leaves the destination available for retry. A probe op names
the new checkout under `<src>/worktrees/<repo name>` and trusts it for Claude in the
config its sandbox reads (a config that is a symlink or over 64 MiB is left alone, and
the rewritten one keeps only its permission bits); the brief is staged in `~/.local/state/babysit-pr/workspace-prompts`
there. Files attached in the dashboard are copied first, each under a new name, into
`~/.local/state/babysit-pr/attachments` there (a private folder, pruned like the
uploads here), and the brief names those copies; a failed copy fails the launch before
anything is typed. Every agent on the worker can read every copy, as every agent here
can read the uploads: babysit-bwrap makes the folder and binds it read-only, so on a
Linux worker an agent started by an older babysit-bwrap cannot see it (start it again);
Agent Safehouse grants all of `~/.local/state/babysit-pr`, so on a macOS worker any
agent there can also change a copy. Only lines after the brief's last attached-files
heading that name an upload in the attachments folder are copied, never any other file.
Messages to a worker's agent copy theirs the same way, once the message is otherwise
accepted. The worker's own `wt.py` then runs over ssh with `BABYSIT_WORKER=<id>`, `--gpg`
when the machine has the `gpg` label, and `--exit-watch-json` for **Quit the agent when
it is done**: it prints the exit watch instead of recording it, and the dashboard
records it with the machine. Clone locks hash the machine with the clone. The checkout
and agent are verified through probe ops and `herdr --machine`.

A new task in an existing directory of the worker (the request's `directory`, from the
dialog's **Work in an existing directory, as it is** or `wt --dir <path> --machine <id>`)
makes no checkout there. One probe op (`wt_directory`) checks that the path, absolute or
under the worker's home, is the top of a Git checkout, and answers its real path, the
clone its launches lock (the checkout itself, or the clone a linked worktree belongs to,
read from the worktree's layout as the sandbox reads it), its branch when it is on one,
and the GitHub repository its `upstream`, else its `origin`, names, when one does; it
trusts the checkout for Claude as above, and refuses the home directory or one above
it. It runs before the lock, since it names the clone to lock; the worker's `wt` reads
the checkout again under it. The repository needs no remote, so nothing is
cloned and nothing here names a repository to check it against: a person chose that
directory on that machine. The launch then holds that clone's lock, compares the
deployed commit and syncs skills as for any launch, and runs the worker's `wt --dir
<real path>` with the same agent options, which opens a workspace on the checkout, or
splits a pane in the one already open, and refuses a checkout whose workspace has an
agent. A refusal there fails the launch (nothing was typed); once `wt` returns, trouble
makes it uncertain. Only the workspace and the agent are verified afterwards, by the
checkout's real path, since the checkout was not made by the launch. Placement never
chooses for it: the request names the worker, Auto is refused, and the worker must
still be able to take it (enabled, reachable, its sandbox and Docker labels, room, for
which it waits like other launches).

Exit watches on workers
(these, scheduled launches there, and worker cron runs) are followed every minute, in
the background, the way local ones are (`workspace_exit`), through the worker's herdr:
the agent's own pane is pinned, its process is named by herdr's `argv0` where it
reports one (macOS) or else its first argument (herdr on Linux, where babysit-bwrap's
`bwrap` processes share the foreground until the agent exits), worker paths are
compared as strings, and the
transcript is read there through probe ops (`sessions`, `first_turn`, `turn`,
`fingerprint`). Its session is the one in the checkout, among the newest five of the
agent's kind, whose first prompt carries the brief's marker; the worker's clock is
never compared with this one's. Once it confirms and stays idle the agent is exited
there (Codex with Ctrl-D, Claude with a typed `/exit` and Enter), and an exited `wt`
agent's pane or workspace is closed as here. A watch stops after a week, once the
worker leaves the registry, or after 30 looks in a row the worker did not answer (ssh
or the probe's deadline failed, or its herdr failed: from here those cannot be told
apart). Anything else the worker answers leaves the agent open at once, but a
transcript it will not read is skipped while looking for the session, and a turn it
cannot identify yet is waited for. A worker cron run's pane is closed only while it
still holds the agent's shell.
Their records name the workspace qualified (`<id>/w1`), so no dashboard takes it for
one of its own.

Handle on a verified checkout stays on that checkout's machine;
choosing another is refused. `GET /api/placement?repo=&agent=&account=&docker=1`
previews where Auto would place a launch and which machines can take it;
`GET /api/machines` lists the machines with their cached loads and placement verdict,
which the Workspaces badges poll once `/api/status` reports `workers` (absent without
a registry, so a single machine never asks). The experimental Workspaces tab lists each
enabled worker's worktrees read-only (see the workspaces reference).

### Skills on workers

A worker with `skills` gets each from this user's chezmoi source, never from the applied
copies in `~/.claude/skills` or `~/.codex/skills`: the dashboard runs outside any
sandbox, but agents here may write those (Safehouse grants `~/.claude` and `~/.codex`),
while `~/.local/share/chezmoi` is read-only to them. So a skill edited in place reaches
workers only once it is in the chezmoi source (`chezmoi add` or `chezmoi re-add`, or a
commit pulled there). A skill is the target `~/.claude/skills/<name>`, else
`~/.codex/skills/<name>`, which `chezmoi archive --format=tar` renders (`dot_`,
`executable_` and other source prefixes resolved, templates executed; a `run_` script
inside a skill's target is synced as a plain file, never run). chezmoi runs by absolute
path (`/opt/homebrew/bin/chezmoi`, or `BABYSIT_CHEZMOI` in the dashboard's environment),
with stdin closed, only this user's home (from the password database) and the system
`PATH` in its environment, no TTY or pager, externals not refreshed and a 30 s deadline;
a template needing a password manager fails. `~/.config/chezmoi` is not read, since its
config could name another source or add hooks: chezmoi gets `--source` set to
`~/.local/share/chezmoi` under that home, and an empty `--config`, its persistent state
and its cache in `--home/chezmoi/` (private), so neither the user's config nor a cache
an agent could write here steers what is rendered. Templates therefore see no `data` from
the user's config, and an external under a skill's target would be downloaded into that
cache rather than taken from the user's. A target chezmoi does not manage is refused: "not in your chezmoi source;
add it with chezmoi add". A target that is a chezmoi symlink (as `~/.claude/skills/merge-forward`
links to `~/.codex/skills/merge-forward`) is followed by asking chezmoi for the target
it names, at most twice and only to another skill target, never through the file system.

`scripts/skill_sync.py` takes only the target's folders and regular files (a link,
hard link, device or entry outside the target refuses the whole bundle; `.DS_Store`,
`__pycache__` and `.git` are left out) and re-packs them into one tar, sorted, dated
1970, owned by nobody and keeping only the executable bit, so the same skills always give
the same bytes; at most 8 MiB of files and 2000 entries, and the folder must hold a
`SKILL.md`. The bundle's SHA-256 is its version, and a packing is reused for 30 s, so a
burst of launches packs once.

Before every launch on such a worker (a scheduled launch or cron run, Handle, Create, a
new task, batch review, a sub-task, a resume, a watch's repair there) and after
**Update <worker>** deploys, the dashboard asks the worker (probe op `skills_status`)
for the bundle its manifest records and, for each skills folder, whether it still holds
that bundle's copies. Only when the bundle differs or a folder does not does it stage the
bundle in `~/.local/state/babysit-pr/skill-bundles/` there (`machines.put_file`) and
install it (probe op `skills_install`). The probe is this machine's `remote_probe.py`, as
for every op, so what installs never depends on the worker's deployed copy. Workers
without `skills` are never asked.

A sync fails when it cannot run (a skill missing or refused here, the worker unreachable,
the install refused) or leaves the skills folder the launch's own agent reads (its Claude
account's, the default one's, Codex's or agy's) without the bundle, with the reason the worker
gave (`Permission denied`, say). Other folders it could not write are reported, not a
failure. A failed sync stops cron runs, scheduled launches and sub-tasks: nobody watches
those start, and an agent told to run `/merge-forward` without it, or with last week's
copy, would improvise rather than stop. A launch a person starts (Handle, Create, a new
task) and a resume go ahead with the reason shown on the operation or the resume's
warning, where that person can stop the agent; a repair goes ahead with it in the run's
`worker.log`, since it needs only babysit-pr's own skill.

The install takes the staged file only from that folder, removes it whatever it holds,
checks its SHA-256, and checks every entry again (no absolute path, `..`, control
character, link or device; each skill's folder before its contents, with a `SKILL.md`;
`synced` and `babysit-pr` refused in any case; the same limits). Its targets are every
Claude account's `~/.claude/accounts/<name>/skills`, the default configuration's
`~/.claude/skills`, Codex's `$CODEX_HOME/skills` (or `~/.codex/skills`) and, when
`~/.gemini` is a folder (agy is set up there), agy's `~/.gemini/config/skills`, where agy
reads its global skills (`config` is made private with it when missing):
babysit-bwrap binds an account's `skills` read-only and refuses a link there, and a link
inside it to `~/.claude/skills` would dangle in the sandbox, so each gets real folders.
A missing `skills` folder is made private (0700). `~/.claude`, Codex's home and
`~/.gemini` may be links a dotfile manager made; nothing below them is followed. babysit-bwrap binds each
skills folder read-only and hides `~/.claude/accounts` from a default-account agent under
a tmpfs, but on a Mac worker Safehouse may grant `~/.claude` and `~/.codex`, and an agent
given Docker reaches every file of the user (see Residual below): an account folder or `skills` folder that is a link is
left alone and reported, and every file is created and renamed relative to opened
folders, without following links. Each skill is written as a new private copy beside the
old one; on Linux the two are exchanged in one step (`renameat2` with
`RENAME_EXCHANGE`), so a reader sees one whole copy or the other, and elsewhere (or on a
kernel without it) the old copy is renamed aside and the new one renamed in, leaving the
name missing for that moment. The old copy is then removed; a copy that already matches is
left as it is. Leftovers of an interrupted sync (`.babysit-skill-*`) go first.

`~/.local/state/babysit-pr/skills.json` there, in the state directory no sandbox can
write, records the bundle, each skill's content digest and, per skills folder, the
skills the sync put there. Only those are ever replaced or removed, plus names that are
free or already hold exactly the bundle's copy, which it adopts: a folder or link of the
same name that it did not make is left alone and reported, and skills dropped from
`skills` are removed only where it put them. Before swapping anything the install records
every name it may touch, with no bundle, so an install cut short (killed, or failing to
write the manifest) leaves nothing unrecorded and the next launch finishes it; records of
folders that no longer exist are dropped. The manifest is flushed to disk before it
replaces the old one. `skills_status` digests the installed copies again, so a copy an
agent or a person changed is reinstalled at the next launch; a damaged manifest stops the
sync until it is moved aside. `GET /api/machines` gives each worker's `skills` as last
seen (`state`: `in_sync`, `partial` with `problems` by folder, `out_of_date`, `error`
with `error`, or `unknown` before the first check since the dashboard started; `skipped`
lists folders left alone), and the Workspaces machine badge shows it in its tooltip.

Residual: a worker agent granted Docker (`--enable=docker`) reaches every file of the
worker's user, as the Linux sandbox section says, the skills, the manifest and the staged
bundles included, so it can change what the next launch of every account runs from its
skills and, by rewriting the manifest, which copies the sync treats as its own.

### Home files on workers

A worker with `home_files` gets its agent instructions and helpers from this user's
chezmoi source, as skills do (same pinned `chezmoi archive` command, environment, 30 s
deadline and output limit), from the target `~/.config/babysit-pr/worker-home/<path>`:
a worker's copies differ from this machine's own `~/.claude/CLAUDE.md`,
`~/.codex/AGENTS.md` and `~/.gemini/GEMINI.md` (they leave out Mac-only tooling), so they
are separate files there.
`scripts/home_sync.py` takes each as one regular file (a chezmoi symlink, a folder or
anything else in its archive refuses the bundle; a path chezmoi does not manage is "not
in your chezmoi source; add it with chezmoi add", and one chezmoi leaves out because it
is or renders empty is "empty in your chezmoi source"), at most 1 MiB each, and packs them
into one tar the way skills are packed, keeping the executable bit only for a
`.local/bin/` helper. Its SHA-256 is its version, and a packing is reused for 30 s.

The triggers are the skills' (every launch on the worker and **Update <worker>**), in
probe ops `home_files_status` and `home_files_install`, with the bundle staged in the
same `skill-bundles/` folder. The install takes the staged file as the skills install
does and checks every entry again for itself: only `.claude/CLAUDE.md`,
`.codex/AGENTS.md`, `.gemini/GEMINI.md` and `.local/bin/<name>`, regular files only, no absolute path, `..`,
control character, link, device or reserved helper name, none twice in any case, within
the count and size limits; anything else refuses the whole bundle. `.claude/CLAUDE.md` is written to
`~/.claude/CLAUDE.md` and to `CLAUDE.md` in every account folder the skills sync keeps,
`.codex/AGENTS.md` to `AGENTS.md` in Codex's home as the skills sync finds it,
`.gemini/GEMINI.md` to `~/.gemini/GEMINI.md` (agy's home, not the `config` folder its
skills go in; only when `~/.gemini` is a folder), and
`.local/bin/<name>` to `~/.local/bin/<name>` (0755 when executable in the bundle, else
0644; instructions 0644), making `~/.local/bin` private when it is missing. Each file is
written in `~/.local/state/babysit-pr/home-files-stage/` (private, in the state
directory no sandbox sees), flushed, given its mode and renamed across into its opened
destination folder: never beside its destination, where the agent whose configuration
folder it is (writable under babysit-bwrap but for the named files) could open or link
it before the rename. A destination on another file system than the state directory
cannot be renamed into; that file is reported, with both folders named, and nothing is
written there. No link below the home, `~/.claude` or Codex's home is followed, and a
destination that is a link, a folder, anything else but a regular file or over the size
limit is left alone and reported (it is not stale, as installing again would not mend
it). A destination with other names (a hard link) is stale and is replaced unread: the
rename removes only that name.

Unlike skills, a named file the sync did not write is replaced: the user named it.
Whenever a destination holds content that is neither the bundle's nor what the sync
recorded writing there (a hand-made file, a synced file edited since, one hand-made
again after the sync removed it), that content is kept first in
`~/.local/state/babysit-pr/home-files-saved/` there, named by its path below the home
(`/` written `%2F`) and the start of its digest, so each different content is kept once
and none overwrites another; the install notes where. Hard-linked content is not read,
so not kept. `~/.local/state/babysit-pr/home-files.json` records the bundle, each
entry's digest and, by path, each file it wrote with the digest written (content and
executable bit). A file it records that the bundle no longer holds is removed only while
it still holds what was written; one edited since is left and noted once. Records of
files no entry reaches any more (an account removed, Codex's home moved) are dropped,
and the files left alone. Content is kept before anything is recorded, and every file
the install may write is recorded, with no bundle and both the digest it held as written
and the new one, before the first is written, so an install cut short is finished by
the next launch, or the file removed if its entry was dropped meanwhile. `home_files_status` digests every destination again,
so a file an agent or a person changed is reinstalled at the next launch.

A sync fails as the skills sync does, and also when it leaves a file the launch reads
without the bundle's copy: the launch's own instructions, when named (the `CLAUDE.md`
of the Claude account it runs as, which is the default configuration's for the default
account; Codex's `AGENTS.md` for Codex; `GEMINI.md` for agy), or any helper. The
same rule then applies: cron runs, scheduled launches and sub-tasks stop with the reason;
a launch a person starts goes ahead with it on the operation (`home_files_warning`), a
resume with it in the resume's warning, and a repair with it in `worker.log`. Other
files it could not write are reported, not a failure. `GET /api/machines` gives each
worker's `home_files` as last seen, with the skills' `state` values and `problems` by
file (`claude`, `claude:<account>`, `codex`, `agy`, `bin:<name>`), and the Workspaces machine
badge shows it in its tooltip. Tokens and other secrets are never synced. The Docker
residual above applies to these files and their manifest too.
