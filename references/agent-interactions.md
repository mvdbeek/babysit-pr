# Agent interaction spec

What babysit needs from a coding agent's TUI, transcript and command line for each
thing it does to that agent, and how Claude Code, Codex and the Antigravity CLI (agy)
meet it. A new agent is supported once its column is filled in, each answer is
checked against the real agent, and the screens and records that checking used are
kept as test fixtures.

Every interaction below is written as a **contract**: what babysit must be able to
observe before it acts, what it sends, how it knows the action took, and what it does
when that is uncertain. The rule that runs through all of them: **never send a key
that could land somewhere other than intended**. A key typed into the wrong state is
worse than doing nothing: in the composer it becomes a queued message, at a shell it
runs a command, in a dialog it answers the wrong question. So every action is gated on
a positive reading of the screen (or transcript) that the agent is in exactly the
state the key is meant for, and an action that may have half-happened is reported for
a person to finish, never retried.

Status words in the matrices:

- **shipped**: in use before agy support and covered by the repository's existing
  tests (Claude Code and Codex); not re-checked for this spec.
- **live**: checked against the real agent, with its screens or records kept as
  fixtures.
- **unit**: implemented and unit-tested against fixtures, not run end to end.
- **assumed**: implemented by analogy, not yet seen on the real agent.
- **no**: not offered, with the reason given.

## 1. Facts each agent must provide

### 1.1 Process and launch

| Fact                                                     | Claude Code                                         | Codex                                        | agy                                                                                                   |
| -------------------------------------------------------- | --------------------------------------------------- | -------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Foreground process name (herdr `program`)                | `claude`                                            | `codex`                                      | `agy`                                                                                                 |
| herdr detects it as                                      | `claude`                                            | `codex`                                      | `agy`                                                                                                 |
| Run without permission prompts (sandbox is the boundary) | `--dangerously-skip-permissions`                    | `--dangerously-bypass-approvals-and-sandbox` | `--dangerously-skip-permissions`                                                                      |
| Initial prompt, interactive                              | trailing argument                                   | trailing argument after `--`                 | `-i "<prompt>"`                                                                                       |
| Model / effort flags                                     | `--model`, `--effort`                               | `-m`, `-c model_reasoning_effort=`           | `--model`, `--effort` (efforts `none`…`max`)                                                          |
| Resume a conversation                                    | `--resume <id>`                                     | `--no-daemon resume <id>`                    | `--conversation <id>`                                                                                 |
| Headless repair                                          | `--print --resume <id> --output-format stream-json` | `exec … --output-schema … resume <id> -`     | `--print= --conversation <id> --input-format stream-json --output-format stream-json --json-schema …` |
| Model list for pickers                                   | built in                                            | built in                                     | `agy models` (`id<TAB>label`, cached hourly)                                                          |
| State it may write in the sandbox                        | `$CLAUDE_CONFIG_DIR`                                | `$CODEX_HOME`                                | `~/.gemini` (sign-in never read by babysit)                                                           |
| Global instructions                                      | `CLAUDE.md` in its configuration                    | `$CODEX_HOME/AGENTS.md`                      | `~/.gemini/GEMINI.md` (also `~/.gemini/AGENTS.md` and both in `~/.gemini/config`)                     |
| Global skills                                            | `skills` in its configuration                       | `$CODEX_HOME/skills`                         | `~/.gemini/config/skills` (not `~/.gemini/skills`)                                                    |
| Folder trust prompt pre-answered                         | `.claude.json` trust                                | n/a                                          | `--settings '{"trustedWorkspaces":[<start dir>]}'` on each line (never saved)                         |
| Runs on workers                                          | yes                                                 | yes                                          | yes, signed in there                                                                                  |

### 1.2 Session identity: which conversation does a pane run?

Every per-session action (answer, quit, restart, exit watch) checks that the pane still
runs the expected conversation, immediately before acting.

|                                             | Claude Code                        | Codex                                           | agy                                                                                                                                                                                                                |
| ------------------------------------------- | ---------------------------------- | ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Source of truth                             | herdr hook / `sessions/<pid>.json` | herdr hook / the rollout the process holds open | the conversation agy holds an flock on (`presence/<id>.lock`), named per directory in `cache/last_conversations.json`                                                                                              |
| Exported to child processes                 | `CLAUDE_CODE_SESSION_ID`           | `CODEX_THREAD_ID`                               | nothing                                                                                                                                                                                                            |
| herdr `agent_session`                       | set by herdr                       | set by herdr                                    | **never set** (herdr ignores `report-agent-session` for agy): babysit fills it into herdr's answers, a worker's from its probe (`agy_cli.with_sessions`, `agy_sessions`); two agy agents in one directory get none |
| "Schedule from your own conversation" check | env var equals the watch's session | env var                                         | `latest_session(worktree)` equals the watch's session                                                                                                                                                              |

### 1.3 Transcript

|                                     | Claude Code                                                                                   | Codex                                                      | agy                                                                                                          |
| ----------------------------------- | --------------------------------------------------------------------------------------------- | ---------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| File                                | `~/.claude/projects/<cwd, non-alnum as ->/<id>.jsonl` (per account home)                      | `~/.codex/sessions/Y/M/D/rollout-<started>-<id>.jsonl`     | `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl`                          |
| Working directory from              | each record's `cwd`                                                                           | `session_meta.payload.cwd`                                 | agy's index (`conversation_summaries.db`, `workspace_uris`), read-only                                       |
| Written                             | per record, as it happens                                                                     | per record                                                 | per **step**, when the step finishes                                                                         |
| A turn starts at                    | a typed `user` record (not `isMeta`, not a tool result, not a task notification)              | `event_msg/task_started` (`turn_id`)                       | a `USER_INPUT` step that a person typed (not print mode's "You did not call any tools" nudge); id `step-<n>` |
| A turn is complete at               | `system` `turn_duration`/`stop_hook_summary` with no background task it started still running | `event_msg/task_complete`                                  | a `PLANNER_RESPONSE` that calls no tool, or only `finish`                                                    |
| Final response                      | assistant text after the last tool result                                                     | `last_agent_message`                                       | that step's `content` (a `finish` call's arguments when empty)                                               |
| Prompt text                         | message content                                                                               | `user_message` event or user `message` item (deduplicated) | text inside `<USER_REQUEST>…</USER_REQUEST>`                                                                 |
| Tool call → output link             | `tool_use.id` ↔ `tool_result.tool_use_id`                                                     | `call_id`                                                  | by order: each call of a step is answered by the next `GENERIC` step                                         |
| Model readback                      | assistant `message.model`                                                                     | `turn_context.model`/`effort`                              | `PLANNER_RESPONSE.model`                                                                                     |
| Left out of the viewer              | thinking, meta, sidechains                                                                    | injected context                                           | `thinking`, `SYSTEM_MESSAGE` steps                                                                           |
| Archived copy restorable for resume | yes                                                                                           | yes                                                        | no: the transcript alone does not bring a conversation back                                                  |

### 1.4 Screen states

Read through herdr (`agent read --format ansi`), so styles are herdr's re-encoding:
herdr writes 256-colour codes (`38;5;N`) and resets with `0`, never `39`.

| State                                    | Claude Code                                  | Codex                            | agy                                                                                           |
| ---------------------------------------- | -------------------------------------------- | -------------------------------- | --------------------------------------------------------------------------------------------- |
| Composer                                 | `❯` line between two rules                   | last `›` line                    | `>` line between two rules                                                                    |
| Empty composer                           | only faint (SGR 2) text after `❯`            | faint "Ask Codex to do anything" | only grey (colour 8: `90` or `38;5;8`) text after `>`; after a turn just `>`                  |
| Draft                                    | non-faint text in the composer               | other text after `›`             | default-colour text (a slash command is blue)                                                 |
| Turn running                             | `esc to interrupt`                           | `esc to interrupt`               | footer `esc to cancel`                                                                        |
| Queued input                             | `Queued follow-up inputs`                    | `Queued follow-up inputs`        | `… (alt+m to send immediately)` above the composer; footer `Press up to edit queued messages` |
| Background work that can resume the turn | transcript: unfinished background task       | n/a                              | footer `N task(s) · /tasks`                                                                   |
| Slash menu open                          | `❯ /exit  Exit the CLI` below the lower rule | n/a                              | `> /exit  Exit the CLI` below the lower rule; footer `esc to cancel`                          |
| Exit half-pressed                        | `Press Ctrl-D again to exit`                 | `Press Ctrl-C again`             | `press ctrl+d again to exit` (stays until the next key)                                       |
| Waiting on a question                    | herdr `blocked`                              | herdr `blocked`                  | herdr `blocked` (briefly `done` while a write-in field is open)                               |

On herdr-core (`hc`) screens are plain text: no draft can be told from a placeholder,
so composer judgements are skipped and an exit is submitted whole with hc's idle guard.

## 2. Interactions

Each lists: preconditions babysit checks (all of them, right before the first key);
what it sends; how success is confirmed; what happens when it is not.

### I1. Send a message to a running agent

- **Pre**: pane runs the agent on the expected session; not `blocked` on a question
  (Claude: unless its screen shows the empty composer).
- **Send**: `herdr agent prompt … --wait --until working --until blocked`.
- **Confirm**: the agent starts working or asks something within 8 s.
- **Uncertain**: "sent, no reaction yet": never offered again.

### I2. Stop a turn

- **Pre**: agent working on the expected session.
- **Send**: Esc.
- **Confirm**: herdr reports idle/done (or blocked for a stopped Claude).

### I3. Quit the agent (dashboard **Quit agent**)

- **Pre**: exactly one agent process, started by the pane's interactive shell (not the
  pane's root process); no watch owns the session; no exit watch quits it; terminal not
  scrolled; **no draft in the composer**; an exit attempted once per process; pane exit
  lock held.
- **Busy agent**: Esc and wait for idle (refused instead when the caller may not stop).
- **Settle**: same process, same session, idle, `verify_screen` passes (empty
  composer, no queue, no background tasks, no half-pressed exit).
- **Send**: Claude local: typed `/exit`, Enter only once the composer holds exactly
  `/exit`. Codex: Ctrl-D. agy: as Claude. herdr-core: `/exit` submitted whole.
- **Confirm**: the process leaves the foreground and is gone; else "check the pane".

### I4. Restart with other model / effort / grants

- I3 with stop not allowed, then I5 into the same pane with the new flags and the
  options the process ran with (initial prompt never replayed; `resume_options`).
- **Confirm**: the resumed process names the session and the new settings.

### I5. Resume a recorded session

- **Pre**: session listed for the checkout (or archived and restorable); not owned by a
  watch; not resumed in the last 120 s; on the machine that recorded it.
- **Send**: the agent's resume line typed into an empty shell pane, the message staged
  in a private file (`"$(cat file)"`), never inlined.

### I6. Quit when done (`wt --exit-when-done`, message "Quit the agent when it is done", scheduled tasks, cron)

- **Find the conversation**: launched: the one transcript in the worktree written since
  the launch (agy: from its index); message: the session herdr names; worker: the
  first prompt carrying the marker.
- **Follow**: the marked turn (first turn for a launch; the turn that took the marked
  message for a follow-up; any later input leaves it open).
- **Done**: turn complete and the final response's last line is exactly the marker.
- **Exit**: agent idle; `verify_screen` with the marker visible; same session state
  and transcript fingerprint for `SETTLE_SECONDS`; claimed in the database; rechecked
  under the pane lock; then I3's exit keys.

### I7. Watch handoff (agent exits so the watcher takes over)

- Scheduled from the registered conversation (§1.2); the final response must carry the
  handoff marker, visible on screen; then I6's exit with the transcript turn checked
  again before each key (Claude's second Ctrl-D only while its hint shows).

### I8. Answer a question from the dashboard

The transcript says a question is open; the dialog on screen is what is answered.

|                          | Claude Code                                                                          | Codex                                                         | agy                                                                                       |
| ------------------------ | ------------------------------------------------------------------------------------ | ------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| Tool                     | `AskUserQuestion`                                                                    | `request_user_input(_async)`                                  | `ask_question`                                                                            |
| Recorded                 | when called                                                                          | when called (async: acknowledgment output)                    | when called                                                                               |
| Shape                    | `questions[{question, header, multiSelect, options[{label, description, preview}]}]` | `questions[{question/title, options}]`                        | `questions[{question, options[str], is_multi_select}]`                                    |
| Answers recorded         | `toolUseResult.answers` by question                                                  | tool output                                                   | output `A<n>: …` per question, choices joined by `, `                                     |
| Dialog shows question as | text above numbered options                                                          | text above numbered options                                   | `Question i/N: …` above numbered options, `[ ]` boxes when multi                          |
| Single choice            | digit                                                                                | digit (submits at once)                                       | digit: next question, or submits all on the last                                          |
| Multiple choice          | digits toggle, → next                                                                | not supported                                                 | digits toggle; → next, Enter submits on the last                                          |
| Free text                | digit after options ("Type something."), field shows `ctrl+g to edit`, type, Enter   | navigate to "None of the above", Tab opens notes, type, Enter | digit after options ("Write-in..."), field `Your answer:`, type, Enter (next, or submits) |
| Final submit             | several questions or multi: "Submit answers" tab, `1`                                | per question                                                  | none beyond the last question's key                                                       |
| Not answerable here      | > 8 options; previews with typed answers                                             | > 8 options; multi                                            | > 8 options; typed answers to multi                                                       |

- **Pre** for each question: pane runs the agent on the session and is waiting;
  **the dialog shows exactly this question** (text plus every option numbered as the
  agent numbers it). Nothing is typed until the first question shows.
- **After a partial answer** (any key sent, then a check fails): "Answered in part;
  finish in Collie", never retried from the start.
- Live-verified hazard (agy): while a model retries, the dialog is not up yet; keys
  sent then go to the composer and are queued as a message.

### I9. Change agent (handoff to another agent in the same checkout)

- Read the transcript (must load), I3, then start the new agent with a brief built
  from it.

### I10. Move to another machine

- Claude and Codex only: an agy conversation lives in agy's own index on its machine,
  which babysit never copies.

### I11. Cross-agent review

- A reviewer started in its own sandbox on a Linux worker, requested from a worker's
  broker. Any of the three may review another's work. The reviewer worker's agent must
  be signed in there: `claude auth status`, `codex login status`, or for agy (which has
  no status command) `agy models`, which fails with "Please sign in" otherwise.

### I12. Headless repair

- Resume the conversation in print mode with a JSON-schema result; the result must
  name the conversation and validate. agy's print mode prompts again ("You did not
  call any tools") until `finish` is called; that is part of the same turn.

## 3. Matrix

| Interaction                | Claude Code | Codex   | agy                                                     | Code                                                   | Tests / fixtures                             |
| -------------------------- | ----------- | ------- | ------------------------------------------------------- | ------------------------------------------------------ | -------------------------------------------- |
| I1 send message            | shipped     | shipped | live                                                    | `agent_messages.prompt`                                | `tests/test_workspace_overview.py`           |
| I2 stop turn               | shipped     | shipped | assumed (agy shows "Press esc to interrupt generation") | `agent_messages.interrupt`                             |                                              |
| I3 quit agent              | shipped     | shipped | live (draft refused, empty quit)                        | `agent_messages.exit_agent`, `herdr_handoff.send_exit` | `tests/test_agy_screens.py`                  |
| I4 restart with settings   | shipped     | shipped | live (model change, local Linux); Safehouse grants unit | `change_settings`, `agent_docker`                      | `tests/test_agy_screens.py`                  |
| I5 resume recorded         | shipped     | shipped | live                                                    | `agent_messages.resume`                                | `test_an_agy_conversation_resumes_by_its_id` |
| I6 quit when done          | shipped     | shipped | live (message follow-up)                                | `workspace_exit`                                       | `tests/test_agy_screens.py`                  |
| I7 watch handoff           | shipped     | shipped | unit                                                    | `herdr_handoff.schedule/perform`                       | `tests/test_agy_screens.py`                  |
| I8 answer question         | shipped     | shipped | live (single, multi, write-in, two questions)           | `answer_locked`, `answer_codex`, `answer_agy`          | `fixtures/agy-screens/ask-*.ansi`            |
| I9 change agent            | shipped     | shipped | assumed (I3 + transcript)                               | dashboard `app.js`                                     |                                              |
| I10 move                   | shipped     | shipped | no (I10)                                                | `workspace_move`                                       |                                              |
| I11 cross-agent review     | shipped     | shipped | unit                                                    | `pr_workspaces` review                                 |                                              |
| I12 headless repair        | shipped     | shipped | live                                                    | `pr_supervisor.run_repair`                             | `scripts/test_agy_runner.py`                 |
| Transcript viewer          | shipped     | shipped | live                                                    | `workspace_viewer.Transcript`                          | `tests/test_agy_transcripts.py`              |
| herdr-core (plain screens) | shipped     | shipped | assumed                                                 | `hc_panes`, `submit_exit`                              |                                              |

## 4. Open items

- **agy on workers**: the Antigravity terms forbid using its credentials outside the
  official runtime and pooling one person's entitlement. Running Google's `agy` on
  your own worker, signed in there by you (run `agy` once, as `codex login` is run on
  workers), is neither. babysit never copies or reads `antigravity-oauth-token`.
  Workers are checked end to end against fakes (`tests/test_agy_workers.py`,
  `tests/test_remote_repair.py`), not yet with a real agy on a second machine.
- **agy stop (I2)** and **herdr-core** for agy: not yet seen live.
- **Approval dialogs**: every agent runs without permission prompts inside its
  sandbox; a dialog an agent shows anyway is left to the pane.
- **New agents**: add a column to §1, record its screens through herdr for each state
  in §1.4 (idle, draft, working, queued, background, slash menu, half-pressed exit,
  each question shape), keep them under `tests/fixtures/<agent>-screens/`, and add a
  row of statuses to §3.
