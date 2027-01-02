# PR babysitter

A shared watcher that waits for GitHub CI and PR activity without keeping coding agents alive. Bounded Codex, Claude and Antigravity CLI (`agy`) repairs resume the original conversation in its original herdr pane. agy runs only as Google's own binary, on this machine; see [the supervisor reference](references/supervisor.md#the-antigravity-cli-agy) for how babysit keeps to Antigravity's terms. The local dashboard shows watches, CI, feedback awaiting approval, repair logs, and cleanup readiness.

The skill instructions and operating details are in [SKILL.md](SKILL.md) and [the supervisor reference](references/supervisor.md). Terminals can be kept in herdr-core instead of herdr; see [herdr-core terminals](references/herdr-core.md). The dashboard frontend lives in `assets/dashboard/`; its HTTP server is `scripts/dashboard.py`. `scripts/pr_supervisor.py` owns the queue and repair lifecycle.

The [Send to Babysitter browser extension](references/browser-extension.md) sends
page references and GitHub tasks to the dashboard, starts new workspaces, and sends
follow-ups to existing agents. The dashboard serves it for download from its pairing
page, and the extension says when the dashboard has a newer version. It supports paired direct submission, a monitoring
instruction checkbox, and a token-free handoff to the dashboard's New task dialog.
Turned on in its Settings, it also shows each pull request's newest agent review and
every linked checkout on GitHub's pull request and issue lists and pages, with a button
that opens the item's workspace in the dashboard (in the installed app, if Chrome opens
its links there). An issue's page can start an agent on it, with extra instructions; a
pull request's page can ask questions about it, answered by a read-only Claude that the
supervisor runs, streamed into the page.

The [review sweep](references/review-sweep.md) reviews every open pull request of the
repositories you configure, and every pending review request, from a dashboard cron job:
one reviewer session and report per pull request, nothing posted. Its settings and its
record of finished reviews live in the dashboard (`/api/review-sweep`,
`/api/agent-reviews`); the PR list's review column shows the newest agent review.
Installation and manual testing instructions are in the linked guide.

Keyboard shortcuts work anywhere on the page except while you type in a field or a
dialog is open: **?** lists them, **/** searches the current view, **T** searches every
agent transcript, **N** starts a new task, **[** and **]** step through the views, **B** opens recent updates and **,** opens
Settings. **Settings → Keyboard shortcuts…** (or **?**) changes or turns off each key;
the choice is kept in that browser, and header buttons name their key in their tooltip.

On mobile, selecting a watch card scrolls to its details and actions. Background
refreshes leave the scroll position alone; reduced-motion settings are respected.

Closed and stopped watches load their CI checks and failed jobs when you open them,
once per change to the watch, instead of with every 5-second refresh.

The header bell counts unseen items across the watcher, PR, and issue views. Its log
shows the 10 most recently updated items, combining repeated updates to the same PR
or issue into one entry, including updates seen in both the watcher and PR overview.
Older unseen items still contribute to the count. Opening the bell does not clear
it: open an entry, show its row in the PR/issue list (or its watch details), or
choose **Mark all seen**. Rows hidden by search or filters, or not yet loaded below
the table, stay unseen. History uses the existing per-account visit baseline and is
saved in this browser, with seen state shared between tabs. The first snapshot
without prior history starts quietly. Updates come from existing dashboard
snapshots, including changes discovered on reopening; no extra GitHub polling is
added, and intermediate changes while the dashboard is closed may not be captured.

Notification entries open their latest source inside Babysitter: a selected watch
or a highlighted PR/issue row. Links reveal the item even when filters or pagination
would hide it. Phone alerts also open the source of the latest update. **Mark all
seen** is above the notification log.

Notifications skip the immediate effects of cancelling watches, approving feedback,
and marking feedback addressed. Your own newly added review comments and GitHub
activity are also skipped when the available timeline identifies you and covers
the interval since the last snapshot. CI results, repair outcomes, other people's
activity, and changes with uncertain attribution still notify. Commit authorship
alone does not prove who pushed a change. Existing unread updates are retained;
the suppression applies to the new change, rather than marking the whole item seen.

PR rows have a bell button to **Silence notifications** for that PR, including its
watcher. This preference persists on the dashboard server and applies to every
device on the account until you unsilence it. Silencing clears that PR's unread
notification. Updates observed while silenced are not replayed when you unsilence
it. PR list change highlights still work independently.

CI alerts summarize the completed checks for a commit; individual check progress
and repair starts/retries are quiet. Repair outcomes still notify. Push delivery
waits for 30 seconds without another update to the same PR/issue, combining nearby
updates into one alert and one inbox item.

For **iPhone Home Screen badges and background alerts**, run the dashboard with
the optional Web Push dependency:

```sh
uv run --locked --extra push python scripts/pr_supervisor.py --home /path/to/state dashboard --allow-host your-dashboard.ts.net
```

Open the dashboard over HTTPS, add it to the Home Screen, then open that app and
choose **bell → Enable notifications → Allow**. If an older Home Screen shortcut
opens in Safari, remove the shortcut and add it again. The cat icon's badge uses
the same grouped unseen count as the bell; opening the bell alone does not clear
it. **Disable notifications** removes this device's server subscription.

Subscribed devices keep their inbox and seen state on the dashboard server, so
updates continue while the phone app is closed. Each device has its own seen
state. The dashboard process must remain running and connected to GitHub and the
push service. Its worker checks the existing snapshots every 15 seconds and keeps
the existing overview refresh schedule active; updates can arrive after the next
GitHub refresh. The ten most recent items are displayed, while older unread items
still count. Failed deliveries retry with backoff; expired subscriptions can be
enabled again. Apple requires background pushes to display an alert as well as
updating the badge. Alerts replace the previous Babysitter alert in browsers that
support notification tags.

Push subscriptions, device inboxes, and VAPID signing keys are stored in private
`dashboard-push.json` and `dashboard-vapid.pem` files under the state directory.
Keep both files across restarts. Payloads are encrypted for the subscribed device;
only Apple, Google, and Mozilla push endpoints are accepted. No Apple developer
account or third-party notification service account is needed. Browser-only
notifications continue to work without installing the `push` extra.

Feedback handled by a successful repair stays handled when code moves to another
line or the same PR watch is re-registered. Changes to the comment text still need
fresh approval. Resolved GitHub review threads and empty reviews are removed from
pending feedback on the next successful poll. For feedback already addressed in
code but still unresolved on GitHub, use **Mark addressed** on the individual item.
This clears that item locally without starting a repair or changing GitHub; it
requires the displayed batch to still be current. Blocked repairs retain their
feedback until handled successfully or explicitly marked addressed.

## Voice assistant

The microphone in the header (or **Alt+V**, **Option+V** on a Mac) listens for a
request in your own words: "walk me through what needs me", "why is CI failing on
galaxy 1234?", "tell the agent to rebase on main", "set this one aside". (Option+V
types a character in text fields, so it does nothing there.) The field beside it
takes the same requests typed, which is the way in on browsers without speech
recognition, or by the phone keyboard's own microphone. The bar follows you into open
dialogs and the workspace viewer.

Claude Sonnet answers, aloud unless **Speak replies** under **Help** is off, and then
listens for your reply, so a walkthrough goes on item by item ("next", "what did the
agent say?", "tell it to fix the lint error"). **Keep listening** keeps the microphone
on between requests. Each answer takes a few seconds; the bar shows what Claude is
reading meanwhile.

A request goes once you have been quiet for a moment, shown by a line under your words
that runs out; any word starts it again, and a sentence left on "and", "to", "the" and
the like waits longer. Tap the microphone to send at once. **Wait after I stop talking**
under **Help** sets how long: a moment, a little (1.6 seconds) or longer.

- **What it can read**: the Needs you list, a pull request's checks, a failed check's
  annotations and the end of its job log, reviews and open threads, issues, an
  agent's recent conversation and its checkout's changes. These are read-only tools
  over this dashboard's own API; Claude gets no other tools.
- **What it can do**: show a tab, an item's row or an agent's conversation; message
  an agent; and run the dashboard's own commands, such as filtering, sorting and
  searching lists, pressing a row's button, answering an agent's question, and
  opening New task filled in.
- **What you confirm**: anything that changes something (sending a message, answering
  an agent, pressing a button that starts, stops or removes something, changing a
  setting) waits, outlined, until you say "confirm" or "cancel". Only you can
  confirm: the bar handles "confirm", "cancel", "start over" and "stop listening"
  itself, and they never go to Claude. You have 45 seconds, counted from when the
  question has been read out; a long message is read out by its first words, and shown
  whole.

Every exchange is kept in a transcript, to see later where talking to the assistant
goes wrong: what the microphone heard (with the recognizer's other guesses, how long
you spoke and whether the pause or a tap sent it), what Claude looked up and with what,
what it answered and proposed, what each action did, what was read out and for how
long, and what became of each confirmation. It is one JSON line per event in
`~/.local/state/babysit-pr/voice/transcripts/<date>.jsonl` (mode 0600), kept for 30
days. Read it back as a conversation with

```sh
uv run python scripts/voice_assistant.py transcript             # the last day
uv run python scripts/voice_assistant.py transcript --days 7    # the last week
uv run python scripts/voice_assistant.py transcript --json      # the raw events
```

The supervisor answers each request with your Claude login, because the dashboard
service cannot read it from the Keychain, so the watcher service must be running.
Requests use your Claude subscription. Chrome sends speech to Google for recognition;
Safari recognizes it on the device or with Apple. The microphone needs the dashboard
over HTTPS (or localhost).

## What needs you

The dashboard opens on the **Needs you** tab: one list of everything waiting on you,
merged from the watcher, your pull requests and issues, the Workspaces tab, scheduled
tasks and cron jobs. Each row names one item, the reasons it needs you, and where to
act: **Show in …** opens the tab that lists it and, for pull requests, issues and
watches, reveals its row with every action that row offers, beside **Open in Collie**
and **GitHub** links when they apply. A pull request whose review is requested from
you offers **Review pull request**, the same prefilled task dialog as the Pull
requests tab's batch action, started with the main reviewer from Settings, and
**Review with Claude** (or **Review with Codex**) for the same review from the other
agent; once its workspace exists the card links those instead. With two or more
requested reviews, tick each card's box (or **Select all**) and press **Review N
selected…**: the Pull requests tab's batch dialog opens on the review task, starting
with the main reviewer, and each review is scheduled apart from the next. Any card
with a workspace the dashboard may remove offers **Clean up**, finished or not, and
the Tidy up group offers **Clean up N workspaces…** for all of its cards: both open
the Workspaces tab's confirmation, which lists what would be lost row by row and
removes nothing until you confirm (at most 50 at a time). Each row there can be
unticked, or all of them at once, to clean up only some. An item
mentioned by several sources appears once, with all its reasons; a watched pull
request with a workspace is one row. Rows are grouped by the kind of work, newest
activity first, and a group heading collapses its rows:

- **Answer an agent**: a blocked repair, a new watch waiting for you to exit the CLI
  session it resumes, feedback awaiting your approval (items you approved are queued,
  not waiting), a workspace agent waiting for your answer, or a cron agent that
  stopped without finishing.
- **Review or merge**: your pull request approved with green CI and no open threads,
  a pull request whose review was requested from you or from a team you are on, or a
  workspace agent that returned to its prompt and has not been looked at yet (herdr's
  **done**; an agent merely sitting idle needs nobody).
  Pull requests where you were **mentioned** also appear here, including merged or
  closed PRs whose discussion may still need a response, while another person
  (not a bot) commented, reviewed or edited last, within the last two weeks. Once you
  reply or act on the pull request, or only labels, milestones, references or commits
  follow, the mention needs nobody. An open pull request whose last activity is
  unknown still counts. This marks a mention, not a verified unanswered question;
  use **Wait for activity** to set it aside.
- **Unblock**: your pull request, not a draft, with failing CI and no live watch (a
  watch repairs it itself; a paused one does not), changes requested or unresolved review threads
  on your pull request, a workspace launch that failed in the last day or needs
  checking, a scheduled task that needs checking or was missed or failed in the last
  day, or an enabled cron job whose last run failed.
- **Tidy up**: a watch whose pull request merged or closed while its checkout is still
  on disk, a workspace whose linked
  items are all closed or merged (with the blockers that would stop its cleanup, on a
  worker too when that is work left behind), a herdr workspace whose checkout is gone, or
  a registered worktree that is no Git checkout any more.
- **Pick up**: an issue assigned to you with no open linked pull request, no checkout
  and no scheduled task, or a [snoozed conversation](#snoozed-conversations) whose time
  has come.

Items with no activity for two weeks are **Parked**: listed last, folded, and left
out of the counts, unless an agent is waiting for an answer on them. **Wait for
activity** sets a row aside into **Waiting on others**, folded at the end, until
something happens on the item; later activity, or a reason it did not have yet,
brings it back by itself, and **Resume** brings it back now. An entry whose item has
not been listed for a month (merged, closed or cleaned up meanwhile) is forgotten.
For a watch, activity means it started or changed status, not its routine polls. Set-aside items are kept per GitHub login in the
private `attention-triage.json` file in the state directory, so every device sees the
same list (`POST /api/attention-triage` with `{"login", "key", "action": "wait" |
"clear"}`).

The tab's badge counts the rows; the **Watcher**, **Pull requests**, **Issues** and
**Workspaces** tabs show a red badge only while something on them needs you, so a
plain tab needs nothing. The header shows **N waiting** while agents (workspace or
cron) are waiting for an answer; it opens this tab. The list refreshes every 5
seconds while shown and every 30 seconds otherwise, from the snapshots the dashboard
already keeps: the pull request and issue overviews on their usual five-minute
cadence, the watch queue, the workspace inventory as last scanned (a scan is only
started from the Workspaces tab), scheduled tasks and cron runs. No extra GitHub
requests are made. The server builds the feed at most every 5 seconds for all tabs
and devices; **Refresh** builds it at once. A source that fails is named in the
status line while the rest of the list still shows. `GET /api/attention` serves the
feed with the same access restrictions as the other API routes (`?refresh=1` skips
the 5-second cache); `scripts/attention.py` builds it.

### Alerts and the badge follow what needs you

**Alert and badge only for what needs you**, in the bell's notification section, is on
by default for each GitHub login and applies to every subscribed device. While it is
on, a phone alert is sent for a change to an item on the Needs you list and for an
item that newly needs you (an agent waiting for an answer, a failed launch), and the
Home Screen badge shows how many items need you rather than how many updates are
unseen; the bell's log and its own count are unchanged, and silenced pull requests
neither alert nor count. While the feed cannot be read, nothing is sent rather than
falling back to every update. The push worker reads the feed every 15 seconds while a
device is subscribed. Turn the preference off to get the previous behaviour: an alert
for every unseen update and a badge with the unseen count. The preference is saved with the push
state in `dashboard-push.json` (`POST /api/notification-focus` with
`{"login", "focus": true | false}`). As before, the background badge changes with
each alert, and opening the dashboard brings it up to date.

### Status line and compact rows

Every pull request and issue row shows one line under its title with what is running
against it: its watch (**Watch: Repairing**, **Blocked**, …), the agent in its
workspace (**Agent: blocked**, **working**, **done**, **idle**) and a pending
**Scheduled** launch. The line reads the snapshots the page already polls. **Compact**,
beside the search box on both overviews, folds the author, review status, role, CI,
assignee, comment and date columns away and moves the CI and review state onto that
line, leaving the repository, the title with its status line, and the actions. One
choice covers both overviews and is kept in this browser.

## Running agents

The **Agents** tab lists every agent herdr runs, on this machine and on each enabled
worker, wherever it was started: your own launches and `wt` sessions, babysit watch
repairs, and cron runs. Agents at work come first, the latest to start on top; every
other agent follows by when it was last active, the most recent on top, whichever
machine it runs on. Each row says what the agent is doing, how long it has been
working or how long ago it was last active, which machine and checkout it runs in, its
terminal title (for agy, which sets none, agy's own title for the conversation, or its
first prompt until it has one),
the pull request or issue the Workspaces tab linked to that checkout, and **Watch** or
**Cron** when babysit started it. You can filter by machine, state and who started the
agent, and search by repository, branch or title: **Filters** beside the heading, or
the search key `/`, unfolds these controls. While they are folded away, each filter in
use shows beside the heading, where a click removes it. The tab's badge counts the running
agents and turns red while any of them waits for you. Each machine badge on the
Workspaces tab opens that machine's agents here.

Choosing an agent opens the workspace viewer on its session. On a wide screen the viewer
docks beside the list, so you can move between agents without closing it; on a phone it
opens full screen. Its transcript, live status, **Stop turn**, **Quit agent** and
answers to the agent's questions and dialogs work there as they do elsewhere. Its
**Terminal** tab shows the pane's own screen (see
[the workspace reference](references/workspaces.md)).

The list comes from `GET /api/agents`: `herdr agent list` and `herdr workspace list` on
each machine, cached in the dashboard and refreshed in the background, every 3 seconds
for this machine and every 10 for a worker. Nothing is read while nobody looks: the tab
asks every 3 seconds while it is shown, and every 30 seconds otherwise, for its badge. A
worker that does not answer keeps the agents last seen there, and the status line says
why. An agent was last active when its session last wrote its transcript, so the order
is the same after the dashboard or herdr restarts. The dashboard reads those times from
this machine's session stores and asks each worker for its own, again whenever herdr
reports a change in a machine's agents and otherwise once a minute. An agent with no
transcript yet counts from its checkout's last change on the Workspaces tab, or from its
last change of state. How long an agent has been working is what this dashboard has seen
since it started. Origins come from the watcher's queue (a watch not yet ended that owns
the session) and from cron's running runs (the pane they launched).

## Your pull requests

Use **Pull requests** to switch to the
PR overview and **Issues** for the issue overview; tabs support keyboard navigation,
browser history, and direct links with `#attention`, `#watcher`, `#prs` or `#issues`. The PR table has separate repository, author, and draft/ready-for-review columns,
plus opened and last-updated timestamps. Click a metadata column heading to sort; click
again to reverse it. Mobile layouts provide equivalent sort controls. Dates sort
chronologically, other columns by their displayed text; missing metadata stays
at the bottom. Last updated (newest first) is the default. Sort selection survives
refreshes and filtering within the page. Ready for review means the PR is not a
draft; it does not imply reviewer approval.

Both tables render 50 rows at a time. Scrolling to the end of the table, or clicking
**Show 50 more**, appends the next 50 rows. Changing the search, a filter, or the sort
restarts at the first 50; background refreshes keep the rows already shown. The match
count and the since-your-last-visit counts cover the whole filtered list, not only the
rendered rows.

Use **Pin** beside a PR or issue number to keep it at the top of its overview;
**Unpin** restores its normal position. Pinned items still obey search and filters,
and the selected sort direction applies within both pinned and unpinned groups.
Pins apply before the 50-row window, so a matching pin from a later page appears
at the top. Pinning keeps the current window size and does not count as GitHub
activity, register a repair watch, or create a workspace.

Pins are saved in this browser and dashboard origin, separately for each GitHub
account and item kind, under `babysit-pr:pins-prs:v1:<login>` and
`babysit-pr:pins-issues:v1:<login>`, using GitHub node IDs. Items absent from discovery
stay out of the overview; their pins remain saved in case
they reappear. If browser storage is unavailable, pins work for the current tab
and a notice explains that they cannot persist. Pin controls support Enter and
Space, retain keyboard focus when rows move, and have touch-sized targets on mobile.

The dashboard also discovers open GitHub PRs you authored, are assigned to, are
involved in reviewing (including team requests and completed reviews), or are
@mentioned in (**Mentioned**: the description or a comment names you). **Review
requested** marks the PRs still waiting on a review from you or one of your teams.
It uses the active `gh` account on github.com. No registration is needed. These PRs are a
read-only discovery results. Workspace actions require an explicit click and never register repair watches.
The **Mentioned** search also includes merged and closed PRs where another person
commented or reviewed after they closed and in the last 30 days, so follow-up discussion
after merging remains visible without scanning years of history.
Those rows show **Merged** or **Closed**, have matching
review-status filters, and do not appear as ready for review or needing changes.
The other role searches remain limited to open PRs.

Mention searches are on by default for both PRs and issues. To turn them off, write
`{"mentions": false}` to `overview-config.json` in the watcher state directory
(`~/.local/state/babysit-pr` by default). The file is reread on every refresh, so
no restart is needed; the next refresh drops the **Mentioned** role and its filter
option. A malformed file is shown as the overview's sync error, keeping the last
snapshot.

Search by repository, title, number, or author. The labeled filter row combines
repository, CI state, review status (Draft or Ready for review), and your role.
The Review status column shows a green **✓ Approved** badge when GitHub reports
the PR as approved. It uses the existing five-minute refresh, with no extra API
requests, and keeps the Draft badge visible for approved drafts.
Repository choices come from all discovered PRs; selections survive refreshes
even if a repository no longer has matching PRs. CI states have individual options,
including Error, Expected, No checks, and Unknown.
Dashboard filter pickers, mobile sort pickers, and workspace clone, model, and
effort pickers are searchable: focus a picker and type to narrow its options by label (case-insensitive).
Use arrow keys and Enter to select, or click an option. Escape, Tab, and clicking
outside dismiss the list without changing the selection; reopening starts a fresh
search. The × button clears the option search; choose an **All** option to reset a
filter. No matches leaves the current selection intact. Refreshes preserve both
active filters and an unfinished option search, including filters in hidden tabs.
Long choices wrap in the list and show their full selected label beneath the input.
The two-choice Agent and repair-log source pickers retain native selects; sort
direction remains a button. These short controls do not need a search field.

Each row links to the PR and its checks. CI is GitHub's combined head-ref check
status; “No checks” means GitHub returned no rollup, not a successful build.
“Last updated” is GitHub's PR `updatedAt` (PR activity, not the last poll or CI
completion time). The separate sync timestamp shows how fresh the data is.

Both PR and issue rows combine **Opened** and **Updated** in one compact
**Dates / activity** column, with relative ages and exact local timestamps. Use its
Opened or Updated header buttons to sort by either date (click again to reverse),
or choose Opened or Last updated in the mobile sort menu. Last updated, newest
first, remains the default. Missing dates show “Unknown” and sort last in either
direction. Since-visit activity highlighting targets the Updated section, leaving
the Opened timestamp unhighlighted.

Rows show **Latest activity** beneath Updated: the person
or bot, an action, its own timestamp (hover for the exact time), and a direct link
when GitHub supplies one. The existing queries fetch the last five timeline items
and the latest description edit; there are no additional HTTP requests or polls.
Comments, reviews, labels, assignees, common state/branch changes, and PR commits
are supported. Commit attribution uses the committer and commit time, not the
pusher or push time. This is best-effort activity, not a definitive explanation of
`updatedAt`: edits to older comments outside the window and other event types may
be missing. An unsupported or inaccessible final event shows “Unavailable”; a
missing actor shows “Unknown actor”. Old caches work and gain activity on refresh.

While the dashboard is open, one background worker refreshes GitHub at most every
five minutes; browser refreshes and multiple tabs share the cache. In between, the
dashboard checks GitHub notifications you participate in at the interval GitHub
asks for (usually a minute) with a conditional request, so a quiet check costs a
`304`. A new or updated notification for a PR (or a CI run of yours) or an issue
refreshes that tab right away, and once more if a refresh was already running.
The next check refreshes it again, because GitHub search can take a moment to
list a new PR, review request or mention after notifying about it.
Notifications miss CI results and pushes on other people's PRs, which still wait
for the five-minute refresh. The token needs the `notifications` or `repo` scope
(`gh auth login` grants `repo`); without it the check backs off and the tabs keep
their five-minute refresh (`scripts/github_notifications.py`). Pagination fetches
up to GitHub's search limit of 1,000 PRs per role, with an explicit notice if capped.
Duplicates appear once with all matching roles. Failed requests keep the last
complete snapshot with a visible error. Cached metadata lives in
`pr-overview.json` in the watcher state directory, outside this repository.
The HTTP API is `/api/prs` and uses the same local/tailnet access restrictions as
the watch dashboard. This overview does not require the watcher daemon to be online.

## Your issues

The **Issues** tab lists open GitHub issues that involve the active `gh` account in
any capacity: created (**Author**), **Assignee**, **Mentioned**, or **Participant**
(you commented). It mirrors the PR tab: the same sortable columns, labeled filters,
search, mobile sort controls, and “since your last visit” highlighting, stored
separately under `babysit-pr:seen-issues:v1:<login>`. Columns are repository,
issue title with its labels, author, assignees, your roles, comment count, linked
pull requests, opened and last-updated times, and **Actions**. Filters combine
repository, role, label (a select populated from the discovered labels) and
whether the issue has a linked PR. Search covers repository, title, number,
author, assignees and label names.

**Linked PRs** are the pull requests GitHub reports as closing the issue
(`closedByPullRequestsReferences` without closed, unmerged PRs; merged PRs still
appear, in green), with a Draft marker where relevant. When a linked
PR is already in your PR overview, its CI badge appears next to the link and opens
the same CI details dialog; otherwise no CI is shown and nothing extra is fetched.
Issues have no CI columns of their own.

Discovery runs four searches (`author`, `assignee`, `mentions`, `commenter`; the
`mentions` search follows the same `overview-config.json` setting as PRs) and
merges duplicates with all matching roles, with the same 1,000-result cap notice as
PRs. It shares the five-minute refresh cadence and the GitHub request machinery with
the PR overview (`scripts/pr_overview.py`; the issue definition is
`scripts/issue_overview.py`). Cached metadata lives in `issue-overview.json` next to
`pr-overview.json`. The HTTP API is `GET /api/issues`, with the same access restrictions
as `/api/prs`.

## Watcher workspace actions

PR watches show **Draft** or **Ready for review** beside their monitoring status,
in both the watch list and details. The value follows the regular watcher poll;
older snapshots show **PR status pending** until refreshed. Completed PRs show
**Merged** or **Closed** instead. Branch watches have no PR review status.

Select a watch to **Open workspace** from its details, including branch watches
and completed PR watches. This uses the watch's recorded checkout, independently
of the open PR overview. **More actions** offers native focus and command copying;
**Reopen workspace** restores a closed workspace without starting an agent. Wherever a checkout has a herdr workspace, **Diff** and **Transcript** beside it open a read-only view of its changes against the nearest base branch and of the Claude or Codex sessions recorded in it, which can be searched (parsed transcripts are kept in `transcript-archive.sqlite` under the state home, where they stay once the agent's own session file is deleted, with a compressed copy of that file from which the session can still be resumed); see [the workspace reference](references/workspaces.md). The magnifier in the header (**T**) searches every session kept there at once, on this machine and its workers, whichever checkout it was recorded in. A match in a checkout the Workspaces tab lists opens in that checkout's viewer, where the session can be resumed or its running agent messaged; any other opens alone, where Claude answers questions about its transcript.
Missing or unrelated checkouts show **Workspace unavailable**.

## PR workspace actions

The **Actions** column opens a verified workspace in Collie, at `COLLIE_PUBLIC_URL`
from the dashboard's environment (default `http://127.0.0.1:8787`). Multiple matches open a chooser with
workspace names and agent status. **More actions** offers **Focus in herdr** and
**Copy command**. Opening never sends a task to an existing agent. Only the explicit
native focus action changes herdr focus; creation finishes with an **Open in Collie** link.
Messages that send you to Collie, such as **Workspace ready — Open in Collie** beside
a row or "check it in Collie" in the diff and transcript viewer, link the workspace
there whenever it is known; the viewer also offers **Open in Collie** beside its links.

When there is no workspace, **Reopen workspace** restores a verified checkout
without starting an agent. **Create workspace** requires a task and selects Codex
by default, with Claude also available. Multiple local clones require a choice;
the choice is remembered. If no clone exists, **Clone and create** shows its
destination before submission. It clones the base repository using the existing
`gh` authentication into `~/src/<repo>`, or `~/src/<owner>--<repo>` when the first
path is occupied. Existing content is never overwritten.

PRs with failing CI also offer **Handle failing tests** in the Actions column and
CI details. Issues offer **Handle issue** through the same dialog. PRs you authored
offer **Handle review comments** when a reviewer requested changes or review threads
remain unresolved; the Review status column shows both, and the **Needs changes**
filter lists them. Clicking either badge opens the review summaries and every
unresolved thread's comments, fetched on demand and cached like CI details until the
PR next changes. Its task asks the agent to address the feedback without replying
to or resolving threads on GitHub. Each Handle action prefills an
editable task, which Settings can reword, and reuses the agent, model, and
reasoning-effort selectors. **Handle**
starts a new workspace, including when a matching checkout already exists, so an
existing agent keeps its task. An in-progress launch is reused; after completion,
a later Handle submission can start another task in a separate checkout.

### Scheduled tasks

Tick **Start later** in the Create workspace, Clone and create, or Handle dialog to
choose a start time (in the browser's time zone, up to 30 days ahead) and press
**Schedule**. The request is checked as if it started now, then saved in the
workspace database with the chosen clone, agent, model, effort and task; nothing is
cloned or checked out until its time. A launch already running for the same item
does not block scheduling: the task waits for it to finish, then starts.

The **Scheduled** tab lists waiting tasks soonest first with **Cancel**, and the 50
most recent outcomes: started (with the launch's progress and **Open in Collie**),
cancelled, or not started with the reason, such as the item no longer being listed
or a workspace already created for it. Rows with a waiting task show its start
time. The dashboard process starts tasks, so it must be running: a task due while
it was stopped starts when it returns, and one more than a day overdue is marked
missed instead. If the dashboard stops while starting a task, the task is marked
**Check workspace** and never started again automatically. At most 100 tasks can
wait at once.

A scheduled task's brief asks its agent to end its final response with a
`[babysit-done:…]` line once the task is finished and nothing more is needed. The
dashboard follows the session's first turn. When that turn's last line is the
marker and the agent then stays idle, unchanged and untouched, with an empty input
box, for at least 20 seconds, it presses Ctrl-D the same way an automatic watch
handoff does. The pane, its shell and the worktree stay. A turn that ends any other
way (for example with a question), any later turn, or a changed agent process
leaves the agent open and stops watching. A draft in the input box or a scrolled
terminal only delays the exit and restarts the 20 seconds. The Scheduled tab shows
the result under **Agent:**. A task started immediately is exited only when **Quit
the agent when it is done** was ticked (see below). Sessions
started with `wt --exit-when-done` (see [Worktree helper](#worktree-helper)) are
followed the same way and listed under **Quit when done** on the Scheduled tab.

### Snoozed conversations

To be reminded of a conversation later, write `/snooze tomorrow`, or "snooze this until
Monday, see if the release is out", in its transcript's message box. Its agent runs `wt
snooze` and says the exact time. Until then the card of the conversation's checkout (its
pull request's, when it has one) leaves **Needs you** and its counts, on every device, and
the **Scheduled** tab lists the conversation under **Snoozed** with its note, **Change
time** and **Wake now**.

When the time comes, Needs you lists it under **Pick up** as "Snooze ended", with the
note, and a subscribed phone gets one alert. A card stays in its usual group if something
else there needs you too. The reminder stays until you **Dismiss** it, snooze the
conversation again or write to it from the dashboard. A snooze ends early when something
new needs your answer: an agent in that workspace asks a question, a repair is blocked, or
more feedback awaits approval. Comments, pushes and CI results do not end it, nor does a
question that was already open when it began. Writing to the conversation from the
dashboard ends it too. Nothing runs when a snooze ends: it is a reminder, not a task.

`wt snooze [WHEN] [-m NOTE]` takes `3h`, `90m`, `2d`, `evening` (18:00), `tomorrow` or a
weekday (08:00), `tomorrow 14:00`, `17:30`, `2027-01-31` or `2027-01-31 09:00`, up to a
year ahead, and `off` to end the snooze; without a time it is tomorrow at 08:00. The
dashboard reads it on its own machine's clock and time zone, whichever machine the agent
runs on. An agent can only name its own conversation: on a worker its sandbox's broker
does, here the command does. Snoozes are kept, one per conversation, in the `snoozes` table of
`pr-workspaces.sqlite`.

The skill ships in this repository's [`skills/`](skills/snooze/SKILL.md), next to the
command it runs. The live dashboard links every skill there into each Claude account, Codex
and agy when it starts, and `babysit-bwrap` does on a worker before each launch. A skill of
your own with the same name is left alone. Agents already running on a worker when it is
updated have to be quit and resumed before they can snooze.

### Launches waiting for room

A launch sent to a machine chosen by name (in a dialog's Machine select, or with
`wt --machine` on this machine) that is full, or whose load is not known yet, waits for
room there instead of overfilling it. So does a sub-task an agent asks for from its
sandbox, under Auto too (see [Worktree helper](#worktree-helper)). The launch is checked as
if it started now and recorded as **waiting**, which holds its item as a launch under
way would. The dashboard then places it again every 15 seconds, longest waiting first,
and starts it as the same operation once the machine has room. The **Scheduled** tab
lists waiting launches under **Waiting for room**, each with the reason and **Cancel**.
One that has waited 6 hours, or that can no longer start (its clone or item is gone),
fails with the reason. Waiting launches survive a dashboard restart. Auto still places a
person's launch as before, on this machine when nothing else can take it.

### Disk use

A machine's badge beside the Workspaces heading shows its disk once it is 80% full. A
**Disk** entry under the heading shows what uses it, from the worker's daily
housekeeping: each sandbox cache with its scratch directories, the largest checkouts,
Docker, and what housekeeping last removed. From 80%, Needs you lists the machine
under Tidy up. From 90%, a worker takes no launches: Auto passes it over, it cannot
be chosen by name, and its babysit-bwrap refuses sandboxed launches started there.
The [worker setup](references/worker-setup.md#disk-housekeeping) says what
housekeeping removes and when.

### Handling several issues

Tick the checkbox beside each issue on the Issues tab, or **Select all shown** for
the rows on screen, then press **Handle selected…**. The selection is
kept across filters and refreshes. The dialog takes one agent, model, effort and
task for the whole batch; `{url}` in the task becomes each issue's link. The issues
start in table order, the first now (or at the **Start later** time) and each
later one **Minutes between starts** after the previous; 0 starts them all at once.

Each issue becomes its own scheduled Handle, so every one gets a separate worktree
and agent and appears in the Scheduled tab, where it can be cancelled before it
starts. An issue whose repository has several clones and no remembered choice asks
for one; an issue that cannot start, such as one whose clone destinations are both
taken, is listed as skipped. Issues that fail validation are reported and stay
selected; the rest are scheduled and leave the selection. When several issues need
the same new clone, the first clones it and the others wait for that clone, then
start in it; a second repository of the same name is refused, since it would need
that destination too. A batch takes at most 100 issues. Its task is remembered once
in Previous prompts, as typed, when it is scheduled; `{url}` in a task picked in the
single-item dialog becomes that item's link.

One shared inventory refreshes every 15 seconds while the PR tab is visible.
GitHub metadata, including head repository, branch and SHA, retains its five-minute
refresh. Matches use saved associations, watcher bindings, or verified Git head
provenance. Branch names alone appear only as suggestions. Every action rechecks
Git repository, branch and current workspace identity. Dirty files and unpushed
commits do not prevent opening. Discovery searches main clones directly under
`~/src` and the repository roots recorded by herdr.
Each clone is resolved with three Git calls (config, `rev-parse`, `worktree list`)
rather than five per worktree, and clones are resolved concurrently, so a scan of a
few hundred worktrees takes seconds rather than a minute. Detached and prunable
worktrees are skipped.

`scripts/pr_workspaces.py` owns this integration. `GET /api/workspaces` discovers
resources; `POST /api/workspace-action` accepts a known PR `id`, an `action`
(`open`, `reopen`, `focus`, `copy`, `create`, or `clone-and-create`), and explicit
selection parameters. Requests use `Content-Type: application/json` and
`X-Babysit-Action: workspace-action`, with the same host/origin protections as
watch actions. Repository URLs and commands are resolved on the server.
No browser writes to Collie's API are involved.

Associations, remembered clones, operation status and bounded logs live in
`pr-workspaces.sqlite` under the configured watcher state directory, separate from
`queue.sqlite`. Creation is asynchronous, deduplicated per PR, and serialized per
clone with file locks inherited by helper processes. Verification after launch
rechecks only the new checkout and herdr, not the whole inventory. The dialog shows
progress, logs and errors, polling every two seconds while an operation is queued or
running; it closes with Escape, the Close button, or a click on the backdrop, like
the CI details dialog. Failed operations can be retried explicitly; interrupted or
uncertain launches are inspected and never automatically resubmitted. A verified
existing checkout can be reopened without another agent. Previous operations stay
in the database's `operation_history` table.

Dashboard-created checkouts use `~/src/worktrees/<repo>/pr-<base-owner>-<number>`,
with an unused numeric suffix for collisions. That name lets the Workspaces tab link
the checkout back to its PR; herdr instead labels the workspace
`pr-<repo>-<head-branch>` (plus the same suffix) so it is recognizable. The adapter
runs the repository's portable worktree helper, `scripts/wt.py` (see [Worktree helper](#worktree-helper)),
as `wtpr` directly with `WT_MULTIPLEXER=herdr` and selects the agent explicitly. No
login shell wraps the helper: the user's interactive-shell Safehouse wrappers still
apply because the helper types the agent command into the herdr pane's interactive
shell rather than running the agent itself. Task text plus the canonical PR URL is
stored in a private file under `workspace-prompts/` outside the checkout and passed
with `--prompt-file`. No PR comments or CI watches are added.

**Previous prompts**, under the Task field, searches the tasks you started earlier
workspaces with (every word you type must appear, in any order and case) and copies a
chosen one into the Task field; **Forget** removes one. Tasks are kept in
`pr-workspaces.sqlite` and the picker offers the 500 most recently used; repeating a
task counts another use rather than adding a duplicate. A Handle prefill submitted
unedited is left out, because it is regenerated for each item. The first start after
upgrading seeds the history from the briefs already in `workspace-prompts/`.

**Model (optional)** and **Reasoning effort (optional)** each start at **Default**.
Blank fields are omitted from the launch command; the dashboard never writes agent
configuration or adds model instructions to the task. Model and effort choices reset
when switching agents, and effort choices follow the selected model. Requests can
also set either field independently. With the default model, effort compatibility
is resolved by the agent, since shell wrappers, provider settings and organization
policies can determine the effective model. The operation records the requested
`model` and `effort` (null for Default), not a claim about the provider's effective
configuration. Agent startup/provenance verification and duplicate-launch protection
remain in place. Open/reopen actions do not apply these settings to existing sessions.

**Effort defaults**, under the effort picker in every launch form (New task, Create
workspace, Handle, batch Handle and agent cron jobs), saves a default reasoning effort
for all projects and one for the launch's repository. A launch left on Default uses
the repository's default, else the one for all projects, and the picker shows it as
**Default (high)** with a note naming where it was saved. A default the chosen agent
or model does not support is skipped, falling back to the next one and then to the
agent's own configuration, so it never fails a launch. Defaults are resolved when the
agent starts, so a scheduled task or cron job left on Default follows later changes;
a workspace operation then records the effort it used. They are kept in `effort-defaults.json` in
the state directory (`{"effort": "high", "repos": {"owner/name": "xhigh"}}`) and set
through `POST /api/effort-default` with `{"effort": level}` or `{"repo": "owner/name",
"effort": level}`; an empty effort clears one. The `wt` helpers on the command line do
not read them.

**Allow Docker in the agent’s sandbox**, off by default, passes `--docker` to the
helper (the request field is `docker: true`; New task, Handle, Create workspace and
batch Handle all offer it, and scheduled launches keep it). The helper types
`SAFE_ENABLE=docker <agent> …` into the pane, and the user's `safe` shell wrapper adds
that to Safehouse's `--enable` list, which opens the Docker daemon socket to that one
agent. Agents started without it keep Safehouse's default deny on container sockets.
Docker access gives up the sandbox's filesystem boundary, rootless Docker included: the
agent can run `docker run -v $HOME:/h` and reach every file of yours. The operation
records `docker` (false for reopen).

**Quit the agent when it is done**, off by default, passes `--exit-when-done` to the
helper (the request field is `exit_when_done: true`). New task, Handle and Create
workspace offer it for a launch that starts now. It is hidden under **Start later**,
because a scheduled task's agent always quits when done, and batch Handle schedules
every item. The agent is asked to end its answer with a marker. After it has stayed idle
for 20 seconds, the dashboard exits it and closes its herdr pane, or the workspace if
that was its only pane. The checkout stays, so the session can be resumed. The helper
records the watch in the dashboard's own state directory (`BABYSIT_HOME`), and the
Scheduled tab lists it with the sessions started by `wt --exit-when-done`. The
operation records `exit_when_done`.

**Clone another repository from GitHub**, in New task, starts a task in a repository
that has no clone on this machine. Name it as `owner/name` or paste its GitHub link;
the dialog asks the server (`GET /api/workspace-repos?repo=<owner>/<name>`, which
answers its local `clones` or the `destination`) and shows where it will be cloned:
`~/src/<name>`, or `~/src/<owner>--<name>` when the first path is occupied, as **Clone
and create** does for a pull request. The request then carries `destination` in place
of `clone`, the server checks it is still the free destination, and the launch runs
`gh repo clone` before it branches; existing content is never overwritten, and a clone
that fails fails the task with `gh`'s message. A repository that already has a clone is
chosen in the picker instead, and the dialog says so. New tasks started together for
the same new repository share one clone. Placed on a worker, the task is cloned there
under the worker's own `src`, and `destination` is not used. With no local clone at
all, the dialog opens with this box ticked.

**Work in an existing directory, as it is**, in New task, starts the agent in a
directory that already exists on one machine, in place of a new branch in a worktree.
The directory must be the top of a Git checkout, a clone's own checkout or one of its
worktrees; the repository needs no GitHub remote, and the checkout may be on any branch
or detached. Nothing is cloned, fetched, branched or switched: the agent works on
whatever is checked out. The dialog then asks for the directory alone, an absolute path
or `~/…` (this machine's clones are suggested), and hides the repository, branch, issue
and other-repository fields. The request carries `directory` in place of `repo`,
`clone`, `name`, `base`, `issue_title` and `also`, which it refuses together with it.
A directory is one machine's, so **Machine** offers no Auto here: this machine is
chosen until another is named, and a request with `machine: "auto"` is refused. A
directory on this machine is checked when the task is requested; one on a worker is
checked there when the launch runs, where `~` is that worker's home. The launch runs
`wt --dir` (see the worktree helper below), so a checkout whose herdr workspace is
already open gets the agent in a new pane of it, and one with an agent already open
takes no second one: the task fails before anything is typed. The operation's `subject`
is `{"kind": "directory", "path": …}`, with `repo` when the checkout's `upstream` (else
`origin`) names a GitHub repository, which is also the repository whose saved effort
default applies. An agent cannot ask for one from its sandbox, where a sub-task is
always a new branch, and neither can the browser extension.

**Also work in other repositories**, in New task, lists the other local clones (those
the repository picker offers). Each one chosen is passed to the helper as
`--with <clone>` (the request field is `also: [clone paths]`, at most 4, never the
task's own clone or a clone named like its repository, which the picker leaves out).
Each chosen clone also offers a base branch field; one filled in is passed as
`--with <clone>:<base>` (the request field is `also_bases: {clone path: base}`), and an
empty one leaves the clone's default branch. The branch name is picked so it
is free in every chosen clone, the branch is checked out beside the task's worktree in
each, and the agent's Safehouse sandbox may write and commit there (see the worktree
helper below). The operation records `also` and, once ready, `also_paths`, which the
dialog lists after the result. The follow-up composer's **Docker access** restart keeps
these grants: for each `--add-dir` the agent was started with, the checkout and its git
directory are passed to Safehouse as `--add-dirs` when the running agent can write them
now. An exited session resumed from the composer starts with the shell's normal grants,
without them.

The follow-up composer's **Docker access** checkbox reflects the selected running
agent's current socket grants. Toggle it to restart an idle agent with Docker enabled
or disabled, preserving its exact conversation, pane, directory and supported launch
options without sending a message. Sending messages does not change Docker access;
exited sessions resume using the shell's normal defaults. A busy agent, blocked dialog,
unsent terminal draft, unknown launch option, changed session, or watcher-owned session
prevents the restart. Unknown access is shown as unavailable, never as disabled.
Inspection requires macOS Seatbelt, so the toggle is macOS-only for now. This controls
socket access; it does not start Docker.

**Grant directory…** in a worker session's **More actions** menu gives that session
write access to an existing directory on its Linux worker. Enter an absolute path or a
path under `~/`; the worker checks it against the sandbox's protected paths before
restarting the idle agent in the same pane and conversation. Existing directory grants
and supported launch options are retained. The extra access lasts for that launch;
resuming the session later uses the normal grants. A busy agent, unsent draft, unknown
launch option, or a sandbox whose grants cannot be recovered prevents the restart.
This action requires a dashboard admin, including in report mode. Restarting the sandbox
also ends any temporary credential grants attached to the old launch.

**Grant Docker…** in the same menu restarts an idle worker session with its Linux
worker's rootless Docker socket, as a launch with **Allow Docker** would have it
(`POST /api/workspace-docker-grant` with `{workspace, pane, session, enabled}`). It is
offered on a worker with the `docker` label, once its babysit-bwrap launch shows whether
it has Docker already; an agent that has it gets **Revoke Docker…** instead. A container
can mount any file of the worker's user, so the grant trusts the agent with all of them.
Directory grants, GPG access and supported launch options are kept, under the same
checks and admin requirement as **Grant directory…**; an agent that already has the
requested access is not restarted.

**Grant credential…** in a worker session’s **More actions** menu lets that launch
read a gopass credential for a duration you set in minutes. In **Settings → Credentials**,
add a profile with a gopass entry name and choose its password line or entire entry.
The dashboard saves this metadata in its private auth home. Its service account
needs `gopass` on its `PATH` and permission to decrypt the entry. Profile management
and grants require a dashboard admin, including in report mode.
[Dashboard sign-in setup](references/auth.md)

After approval, the dashboard reads the credential and sends it over SSH stdin to
the worker. The worker puts it in a private directory under `/dev/shm` and exposes
the file through a read-only mount at `/run/babysit-credentials` in the chosen sandbox.
The session receives the path and instructions to avoid printing or recording the
contents. The worker removes the file after expiry, when it sees a different
conversation in that launch, or when the sandbox exits. A process that has already
read the file can keep a copy. The worker account and processes with equivalent host
access can also reach it. This requires a fresh sandboxed launch on an updated Linux
worker. A launch with Docker access can receive a grant too, and the dialog warns that
its containers can reach the file outside the sandbox and keep a copy past expiry.

An agent on this Mac can receive a grant too. Seatbelt fixes what a Safehouse sandbox
may read when it starts, so **Grant credential…** quits the idle agent and resumes its
conversation in the same pane. Safehouse adds `--add-dirs-ro` for one new directory
under `credential-grants/` in the auth home, which no other sandbox can read. The
resumed session's first prompt gives the path and the same handling instructions. The
existing restart checks apply: the agent must be idle, with no unsent draft, no
watcher or exit watch that owns it, and only launch options the restart can preserve.
Docker access is kept as it was, with the same warning. The dashboard checks the agent's own sandbox for read access
and warns if it cannot confirm it. It removes the file when the grant expires, or once
the pane runs another conversation, checking every 15 seconds. It also removes expired
grants after it restarts. A later Docker restart drops the old grant from the
Safehouse command line. The sandbox keeps the read permission until the agent exits,
but the file is gone after expiry.

**Quit the agent when it is done**, beside the agent picker in the follow-up composer,
works for every message, whether it goes to a running agent or resumes an exited
session. It suits a closing instruction such as "approve and merge". The message gets
a line asking the agent to end its answer with a marker, and the dashboard records an
exit watch (the request field is `exit_when_done: true`; the answer carries
`exit_watch`). The watch follows the turn whose prompt carries the marker, in the pane
herdr showed the agent in, and finds the transcript by the session id herdr reported.
That turn must end with the marker. The agent must then stay idle, unchanged and
untouched for 20 seconds before it is exited and its pane closed, as for `wt
--exit-when-done`. A message sent while the agent works joins its running turn (a
Codex steer, a Claude queued command), and that turn is followed. A question, any later
turn, or anything else you write to it after the message leaves it open. The checkbox
clears after each send and whenever the composer opens on another agent. When the agent's pane cannot be identified after delivery, the message
still stands and the status says the agent will not quit by itself. The Scheduled tab
lists these watches under **Quit when done** as `Message: <first line>`.

Codex choices come from picker-visible entries and supported reasoning levels in
`$CODEX_HOME/models_cache.json` (normally `~/.codex/models_cache.json`). This is a
read-only, local cache: the dashboard never starts a Codex session to discover
models. Codex fetches its catalog per client version and every Codex on the machine,
including an auto-updated app-server daemon, rewrites the same cache, so the
dashboard compares the cache's `client_version` with `codex --version` for the
first `codex` on its PATH (re-checked every 10 minutes, sooner when that file is
replaced).
A matching list is offered and remembered in `codex-models.json` in the state
directory; while a different version owns the cache, the remembered list for the
installed CLI is offered instead, or only Default with a note when none is known.
This keeps a model only a newer Codex accepts away from an older CLI, which rejects
it as "not supported when using Codex with a ChatGPT account". When the version
cannot be determined, the last remembered list is offered, or the cache as is. A missing or incompatible cache
leaves Default available; use Codex normally to populate its cache. Cache entries
may become stale, and account/provider access is still enforced by Codex. No
default model is inferred from cache ordering. Claude
choices use the documented `fable`, `opus`, `sonnet`, and `haiku` aliases; Haiku has
no explicit effort choices. Aliases and supported levels require a current Claude
Code CLI and may be restricted or remapped by local/provider configuration.

Overrides are passed to the helper as `--model`/`--effort` next to `--name`,
`--no-focus`, `--repo-path`, `--worktree-root` and `--prompt-file`. The helper
validates both values syntactically before any Git or GitHub call and applies them
only when starting a new session. Codex receives `--model` and
`-c 'model_reasoning_effort="…"'`; Claude receives `--model` and `--effort`.
CLI configuration precedence and organization policies still apply, including
Codex managed new-thread defaults that can change when either override is supplied.
Keep `wt.py`, `claude_accounts.py` and `exit_watch.py` alongside `pr_workspaces.py` when
distributing the scripts; there is no separate installed helper to update.

References (verified against installed CLI help and official documentation):

- [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference)
  describes model/effort overrides and managed defaults.
- [Codex model discovery](https://learn.chatgpt.com/docs/app-server#list-models-modellist)
  documents model-specific effort metadata; the local cache is a private CLI format,
  parsed defensively here to avoid starting an app server during dashboard reads.
- [Claude model configuration](https://code.claude.com/docs/en/model-config) documents
  aliases, model-specific efforts, and fallback/organization restrictions.
- [Claude CLI reference](https://code.claude.com/docs/en/cli-usage) documents session
  `--model` and `--effort` flags.

## Multiple Claude accounts

Keep your existing login as the default, and create each additional subscription
login in `~/.claude/accounts/<name>`. Put `scripts/` on `PATH` to use the
`claude-account` launcher, or invoke it directly from this checkout:

```sh
./scripts/claude-account login work
./scripts/claude-account status work
./scripts/claude-account run work
./scripts/claude-account run work -- --resume SESSION_UUID
./scripts/claude-account list
```

`login` creates the directory and opens Claude's normal browser login. `default`
selects the existing `~/.claude` login without setting `CLAUDE_CONFIG_DIR`, which
preserves its macOS Keychain entry. The launcher uses the existing Safehouse setup.
Settings, plugins, MCP configuration and session history are separate for each
account; this helper does not copy credentials or settings between them. An
explicit account selection removes inherited API keys, OAuth tokens and provider
selection variables so they cannot choose another account instead. Account names
use letters, digits, underscores and hyphens. To register an existing custom
directory, symlink it into `~/.claude/accounts/<name>`.

Select an account for worktree launches with `wt --claude --claude-account work …`
(also accepted by `wti` and `wtpr`), or with the dashboard's **Claude account**
picker. Default leaves the normal shell configuration in charge. Account selection
applies to newly started agents; reattaching a running workspace keeps its agent.
The shell launch preserves the user's `claude` function and forwards the selected
directory through Safehouse. The executable launcher grants that directory only.

Before Claude is typed into a checkout that babysit-pr chose (a `wt`, `wti` or `wtpr`
worktree, a dashboard workspace or a cron job's checkout), that folder is marked
trusted in the global config of the login Claude will use: `~/.claude.json` for the
default, `<directory>/.claude.json` for any other. Claude's "Do you trust the files in
this folder?" dialog would otherwise hold up an unattended start, and
`--dangerously-skip-permissions` does not skip it. Only that folder is added, only when
neither it nor a parent is trusted yet, and a missing or unreadable config is left
alone. Set `BABYSIT_CLAUDE_TRUST=0` to turn this off.

For babysitter registration, use `--agent claude --claude-account work`. Without
that option, registration finds the session among the default, named and current
`CLAUDE_CONFIG_DIR` stores and records the directory belonging to its transcript.
Every new watch retains that directory for repairs and session locks, including
after a daemon restart or a launch into an original pane with a different shell
environment. An ambiguous session requires `--rollout`; a transcript from another
account is refused when an account was explicitly chosen. Existing watches keep
their original environment behavior until deliberately registered again.

Dashboard session discovery includes all named accounts, labels their sessions,
and resumes them using their original store. The Sentry usage reader selects the
Keychain entry for its configured `CLAUDE_CONFIG_DIR` and never falls back to
another account's Keychain entry. New tasks default to the login with the most
quota left (see [Subscription usage](#subscription-usage)), but a running agent or
a repair does not rotate to a different subscription when a usage limit is reached.

Claude's supported multi-account mechanism is documented in its
[authentication reference](https://code.claude.com/docs/en/authentication#log-in-with-multiple-accounts).

## Subscription usage

The header shows the quota left on the login with the most headroom (on the
narrowest phones it floats at the bottom left); select it to see the 5-hour and
weekly windows for Codex and every Claude login (default and named accounts), with
their reset times. Claude's model-specific weekly windows are shown too.

The New task, Create workspace and batch dialogs open on the agent and Claude
account with the most quota left. A login's quota left is its tightest 5-hour or
weekly window; model-specific windows are not ranked, and ties keep the order
Codex, default Claude, named Claude accounts. Choosing **Claude** picks its account
with the most left. Picker options show each choice's quota, and a note names the
best login and, after you choose another, how much the chosen one has left. A
reading that arrives while a dialog is open only fills in a default when none was
known at opening, and never after you change the agent, account, model or effort.
A scheduled task keeps the choice made when it was scheduled. Without any reading
the previous defaults (Codex, default account) remain.

The watcher daemon takes the readings, because the launchd dashboard cannot read
the login Keychain. It reads only while a dashboard has asked in the last 15
minutes, at most every 5 minutes; **Refresh** asks for a new reading, no sooner than
a minute after the last. Readings use the same read-only reader as the Sentry
experiment: the Claude and Codex usage endpoints with each CLI's stored login,
never refreshed. These endpoints are undocumented. The default Claude login uses
the Keychain entry for `~/.claude`; named accounts use the entry for their resolved
`~/.claude/accounts/NAME` directory, as launches do, and macOS may ask once to allow
`security` to read each one.

A failed reading keeps the login's last windows, marked stale, and any window whose
reset time has passed counts as unused. An idle Claude login's stored access token
expires until Claude next uses it, so such a login stays ranked on its last reading.
After any other failure (for example a removed login or repeated endpoint errors), a
reading older than an hour is still shown but no longer ranked. The snapshot is the
private `llm-usage.json` file in the state directory. When the daemon is not
running, or was started before this feature and needs a restart, the dialog says so
and shows the last saved reading.

## Codex updates

Codex started by the babysitter (`wt`, dashboard resumes, cron agents) runs with
`-c check_for_update_on_startup=false`: its startup update dialog defaults to
installing, and a message typed into the pane could land on it. The dashboard checks
the npm registry instead, at most once a day (an hour after a failed check), and
saves the result in the private `codex-update.json` file in the state directory.
When the registry's latest release is newer than `codex --version`, a notice names
both versions. If the `codex` on PATH comes from an npm `@openai/codex` package,
**Update Codex** runs `npm install -g @openai/codex@VERSION` for exactly the version
shown, in a login shell; otherwise update it the way it was installed. New and
resumed agents use the new version; running agents keep theirs.

## Settings

The gear in the header opens **Settings**, kept with the watcher in
`dashboard-settings.json` under its home, so every device that opens the dashboard
sees the same ones. Nothing here changes a running agent; the next task started from
the page uses them.

**Use Codex** is on by default. Turned off, nothing the dashboard or the watcher does
starts Codex: every agent choice leaves it out, a launch that asks for it (a waiting one
or a sub-task too) is refused, its cron jobs are skipped, and a watch whose session is
Codex's is blocked at its next repair; release it again once Codex is back on.
Claude reviews meanwhile, and the usage reading and update notice leave Codex out.
Running Codex agents keep running, and their sessions can still be read, messaged and
resumed. `wt --codex` in a terminal of your own is not affected.

**Main reviewer** is the agent a review starts with: Codex, or Claude. A card on
Needs you whose review is requested offers that agent's **Review pull request** and
the other agent's **Review with …**, so a second opinion is one press away. Any
dialog's Agent selector still overrides it.

**Task prompt** is the task each Handle button prefills: Review pull request, Handle
issue, Handle failing tests, and Handle review comments. Pick one, edit it, and press
**Save prompt**; `{url}` becomes the link to the pull request or issue, and a prompt
without it is refused. A changed task is marked _(edited)_ in the picker, and **Use
the default** restores the page's own wording. The review task asks for a read of the
diff and the code around it; it does not ask the agent to run the tests.

## Services

The health badge in the header opens **Services**, where the two processes behind the
page can be restarted without a terminal: the watcher daemon that polls GitHub and
starts repairs, and the dashboard that serves the page. Each row names the process
(pid, how long it has been up, and the daemon's repair limit) and its state.

**Restart** on the watcher stops the daemon in `daemon.json` and starts a new one
with the same repair limit, as `pr_supervisor.py start` does. The pid is signalled
only when it still names a supervisor, so a stale pid file whose number has been
handed to another program is reported, not killed. Repairs already running are
detached and keep going; the new daemon reconciles their results. A daemon that has
stopped is simply started.

**Restart** on the dashboard stops it so launchd starts it again, which is how a
dashboard picks up a pulled checkout. It exits with a non-zero status, because
`KeepAlive`/`SuccessfulExit` is what starts it again. The page waits for a dashboard
with a different pid to answer and then reloads itself on the new code. A dashboard
that launchd does not own cannot do this: `XPC_SERVICE_NAME` names its job and
launchd is asked which pid holds that label, so a dashboard started by hand, or any
process that merely inherited the variable, says so instead and keeps serving.

## Sign-in

The dashboard can require a sign-in through Keycloak (OIDC), with scoped keys for
scripts and a one-time break-glass link that needs no Keycloak. It is off until
`~/.config/babysit-pr-auth/oidc.json` exists. It then starts in **report** mode, which
refuses nothing: every request is classified, and those that enforce mode would refuse
are counted. The header shows a **Sign in** button or your name (click it to sign
out), and in report mode the number of would-be refusals.

- **Sign in:** the header button sends you to Keycloak and back. Sessions last 7 days idle and 30 days at most on the https host, and 1 hour idle and 8 hours at most on plain-http loopback (that cookie also reaches other local ports). Enforce mode refuses to start until Phase 2 and Phase 3 of the rollout land.
- **Keys:** `pr_supervisor.py auth keys create --kind read` prints a `bsk_read_…` key once. Clients send it as `Authorization: Bearer …`. `auth admin-key` writes the local admin key file.
- **Break-glass:** `pr_supervisor.py auth login-link` prints a link valid once, for 10 minutes. It gives a 12-hour session.
- **Report:** `pr_supervisor.py auth report` lists what enforce mode would refuse, by route and credential kind. `/api/status` carries the total.

Setup, the Keycloak client settings, the policy table and every command are in
[the sign-in reference](references/auth.md).

## Focus tags

Use a local tag to follow related work across repositories in the **Workspaces**,
**Issues**, and **PRs** tabs. Choose **Focus tag** above the tabs to filter all three
views; **Clear tag focus** returns to all work. Existing repository and search
filters still apply. Focus survives reloads and tab changes, and the `?tag=` URL
can be bookmarked or shared with someone using the same dashboard.

Each row has a **Tags** button for adding and removing tags. Clicking a tag on a
row focuses it. Tags are shared by `wt` and the dashboard in
`$BABYSIT_HOME/tags.sqlite` (default `~/.local/state/babysit-pr/tags.sqlite`).
They are local to that dashboard; GitHub labels are unchanged. Use the same
`BABYSIT_HOME` as the dashboard's `--home` when running `wt`.

```bash
# Tag a new or existing workspace; repeat --tag for multiple tags.
wt --tag release --tag backend -r galaxy dev release-fix
wti --tag release https://github.com/galaxyproject/galaxy/issues/123
wtpr --tag release https://github.com/galaxyproject/galaxy/pull/456

# Tag existing work without opening a workspace or starting an agent.
wt tag add release                         # current workspace directory
wt tag add release ~/src/worktrees/other/fix
wt tag add release https://github.com/owner/other/issues/12
wt tag add release https://github.com/owner/third/pull/34
wt tag list release
wt tag remove release https://github.com/owner/third/pull/34
```

Names are case-sensitive, accept spaces, and contain 1–64 characters. Quote
names containing spaces. Tags assigned to a workspace also appear on its linked
issues and PRs, and tags assigned directly to those items appear on the workspace.
The dashboard uses the workspace inventory's known links; `wti --tag` and
`wtpr --tag` record their link immediately. The editor distinguishes direct tags
from inherited ones, which must be removed where assigned. Tags do not spread
transitively from an issue through one workspace to another PR.

`wt --with` applies its tags to each local companion checkout too. For a launch
on a worker, tags are stored by the controller with the machine's workspace key,
so identical paths on different machines remain separate. Advanced CLI callers
can name those keys as `workspace:m:<machine>:<path>`.

## Worktree helper

`scripts/wt.py` is a portable, stdlib-only Python implementation of the `wt`, `wti`
and `wtpr` shell helpers (with `wri`/`wtissue` as `wti` aliases). The `scripts/wt`,
`scripts/wti` and `scripts/wtpr` symlinks dispatch on their own name; `wt.py wtpr …`
with a leading subcommand does the same. It creates (or reattaches to) a worktree
under `~/src/worktrees/<repo>/` for a branch, a GitHub issue or a pull request, then
opens it in a multiplexer with the selected agent started in the left pane:

```sh
wt [--codex|--claude [--permission-mode auto]] [--docker] [--with repo[:base]]... [-r repo] [-p text|-F file [--exit-when-done]] [--model id] [--effort level] [--machine id|auto|local] <base> [branch]
wt [opts] <pr-number>                 # same as wtpr
wt [opts] issue <number|url> [branch] # same as wti
wt [opts] --dir <checkout>            # an agent in an existing checkout, as it is
wti [opts] [--name n] [--label l] [--no-focus] [--repo-path p] [--worktree-root p] <number|url> [branch]
wtpr [opts] [--name n] [--label l] [--no-focus] [--repo-path p] [--worktree-root p] <number|url>
```

`-r <repo>` names the clone `~/src/<repo>` (`galaxy` by default). `-r <owner>/<name>`
names a GitHub repository instead: `wt` uses its clone under `~/src`, the folder
`<name>` or `<owner>--<name>`, whichever is a clone whose `upstream` or `origin` names
that repository (any remote, for a clone with neither, as the dashboard lists clones),
and bases are fetched from that repository with the GitHub token. When neither is,
`wt` clones it first with `gh repo clone` into the first of those two folders that is
free (`gh`'s login and protocol; a fork also gets its `upstream` remote), saying so on
stderr, and then makes the worktree under `~/src/worktrees/<folder>/` (the dashboard
keeps a repository's worktrees under `~/src/worktrees/<name>/` whichever folder its
clone is in). Two folders that both hold something else are refused by name. A clone
kept at `~/src/<owner>/<name>` is still used as that folder. A `-r <repo>` whose
folder is missing is refused with that hint rather than cloned, since a folder name
alone names no repository.

For branch worktrees, `wt` fetches the base from `origin` when that remote exists.
Without `origin`, it uses the requested local base instead: for example,
`wt -r repo main my-feature` creates `my-feature` from local `main` without network
access. Existing local branches are reused, and existing worktrees are reopened.

Without a base (`wt --name`, `wti`, `--with` clones), a new branch starts from the
clone's default branch: the `HEAD` of the remote the base is fetched into, or
`origin/HEAD`. `git clone` records that, but `git remote add` does not, so without it
`wt` asks GitHub (`gh api repos/<repo>`) for the default of the repository it fetches
from, when that fetch would get the token. Failing that, it uses whichever of `main`
and `master` the remote, or else the clone, committed to last, and says so on stderr;
`git remote set-head origin --auto` records the real default for next time.

A branch that is already checked out is opened where it already lives -- the main
clone for `wt main`, or a worktree created under a different directory name --
instead of failing on git's refusal to check the same branch out twice. The reused
path is reported on stderr.

`--dir <checkout>` starts the agent in an existing Git checkout as it is: `wt` makes no
worktree and creates or switches no branch, and fetches nothing. The path (relative
paths and `~` are resolved here, symlinks followed) must be the top of a checkout, a
clone's own or one of its worktrees, on any branch or detached; a directory inside a
checkout, a bare repository and a folder that is no repository are refused, so Git
never finds a repository in a parent. The home directory itself, or one above it, is
refused too, as the agent's sandbox may write the whole checkout, and so is a checkout
whose Git directory cannot be read from its layout (a submodule, `--separate-git-dir`,
a worktree of a bare repository), since that is what the sandbox is granted. It needs
no GitHub remote. It takes no branch,
`-r`, `--with` or `--review`, and is an option of `wt` only. In herdr (and herdr-core)
a linked worktree opens under its clone, as other worktrees do, and a clone's own
checkout gets a workspace of its own, labelled with the directory's name. It too is
opened with `herdr worktree open`, as a worktree of itself: herdr lists no checkout for
a workspace made with `herdr workspace create`, and the dashboard finds a workspace's
diff, transcript and agent by its checkout. A workspace someone made that way in the
repository is taken over by the open, and counts as already open from then on.
A workspace already open on the checkout is kept: the agent is typed
into a new pane split off its first one, since its own panes may hold a shell in use,
and a run typed by a person then focuses that workspace. A checkout takes one agent
this way: when herdr lists an agent in a workspace on it, `wt` refuses rather than
start a second one in the same files. `--exit-when-done` follows the pane the agent was
typed in. tmux and cmux reattach to a session of that name as for any other run. With
`--machine <id>` the path is that worker's (absolute, or `'~/…'` for its home) and
nothing about it is read here: `wt` hands the dashboard a New task with `directory`,
which needs a prompt, and the worker's own `wt --dir` starts the agent there. A shell
expands an unquoted `~` to this machine's home before `wt` sees it, so a path under
this machine's home is sent as `~/…` instead, with a note on stderr. `auto`
is refused, since a directory is one machine's, and `--docker` alone never moves a
`--dir` run to the Docker worker. Inside a sandbox that hands its tasks to the
dashboard `--dir` is refused: a sub-task is a new branch. On Linux the agent's
babysit-bwrap is given the checkout and its Git directory as for any launch, so a
clone's own checkout that has linked worktrees is refused there (its Git directory is
shared with them); name one of the worktrees instead.

`--with <repo>` (repeatable; a name under `~/src` or a clone path) is for changes that
span repositories. Safehouse only lets the agent write to its own worktree and that
repository's git directory, so it could edit another clone's worktree but not commit
there. With `--with`, the same branch is checked out in each other clone too, under
`~/src/worktrees/<clone>/<branch>`: a linked worktree already holding the branch is used
where it is, an existing local branch is reused, and otherwise the branch starts from
the base after a colon (`--with other:master`) or that clone's own default branch,
found as above, so clones whose defaults differ (`main` beside `master`) can share a
task. A clone path containing `:` cannot be named; Safehouse refuses one anyway. A branch checked out in the other clone's own
working tree is refused, so main checkouts are never handed to the agent. Every clone is
checked before any of their checkouts is made. The grant list is staged in a private
`$TMPDIR` file like the prompt, and the agent line is typed as
`SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}$(cat '…') <agent>
--add-dir <checkout>… -- …`. That extends the list `safe.env` already exports, so
Safehouse grants write access to each checkout and its git common directory to that one
agent. Each `--add-dir` still lengthens the typed line, so a line over 1000 bytes is
refused rather than silently dropped. A prompt gets a closing note listing the extra
checkouts. Reattaching to a running agent creates the checkouts but warns that the
agent keeps its old sandbox. Safehouse splits its lists on `:`, so a path containing
one is refused.

Write access to another clone's git directory includes its `hooks/` and `config`, which
run outside the sandbox the next time you use git there. Safehouse already grants the
same for the task's own repository; `--with` extends it to the chosen clones only.

`--permission-mode auto` (all three commands, Claude only) starts Claude in its auto
permission mode instead of bypassing its permission checks; the agent still runs in the
sandbox. The shell's `claude` function always adds `--dangerously-skip-permissions`, so
on macOS the line calls the `safe` function that `claude` wraps instead, with the same
prefixes: `SAFE_ENABLE=docker safe claude --permission-mode auto …`. On Linux
babysit-bwrap is given `claude --permission-mode auto …` in place of the bypass flag.
Claude Code holds messages between a session that bypasses permissions and one that
prompts (auto counts as prompting) for approval, so an agent started this way receives
follow-ups from an orchestrating session in auto mode, while messages from bypassing
sessions, such as dashboard-launched reviews, wait for approval. Without the option the
typed line is unchanged. It is refused with `--codex`, which has no equivalent. A
dashboard **Docker access** restart keeps the mode, as it keeps every known launch
option; a session resumed from the dashboard after it exited starts through the shell's
`claude` function again, so it bypasses permission checks as before.

To use it from a shell, put `scripts/` on `PATH` or symlink the three launchers into
a `bin` directory; no `source` is needed. `WT_MULTIPLEXER` selects `herdr`, `hc`
(herdr-core), `tmux`, `cmux`, `none` or `auto` (the default) from the environment or
from `KEY=VALUE` lines in `~/.config/worktree/config` (`$XDG_CONFIG_HOME` is honoured;
the environment wins). `auto` uses herdr-core where babysit-pr is set to it
([references/herdr-core.md](references/herdr-core.md)), otherwise herdr when `herdr`
is installed and either `HERDR_ENV=1` is set or `herdr status server --json` reports
a running server, then cmux when
`CMUX_SURFACE_ID` is set, then tmux, then `none`. A program cannot change its
caller's directory, so with `none` the helper prints the worktree path on stdout
(everything else goes to stderr); a shell function turns that into a `cd`:

```sh
wt() { local d; d="$(WT_MULTIPLEXER=none command wt "$@")" && cd "$d"; }
```

Prompts (`-p`, `-F`) are staged in a private `$TMPDIR/wt-prompt.*` file and the
typed agent command reads it back with `"$(cat '…')"`, so the line the multiplexer
types stays short whatever the prompt's size (canonical tty input silently drops
lines over 1024 bytes on macOS). A prompt only applies to a session being created;
reattaching to an existing worktree warns on stderr that the prompt was ignored.

`--exit-when-done` (all three commands) is for unattended sessions, such as per-PR
reviews fanned out by a cron agent, that should end once they are done. It needs a
prompt and herdr, and is refused before anything is made with tmux, cmux or `none`,
because the dashboard finds, exits and closes the agent through its herdr pane. The
prompt gets the same closing instruction scheduled tasks use, asking for a
`[babysit-done:…]` last line. Before typing the agent command, `wt` records a watch
(workspace, pane, checkout, agent, marker and start time) in the `exit_watches` table
of the dashboard's `pr-workspaces.sqlite`, under `$BABYSIT_HOME` or
`~/.local/state/babysit-pr`; Safehouse already lets agents write there. On a worker
machine the dashboard passes `--exit-watch-json` as well: `wt` prints the watch as JSON
instead, for the dashboard to record, and `--exit-when-done` without it is refused. The
dashboard follows it like a scheduled task's agent: once the first turn ends with
the marker and the agent stays idle for 20 seconds, it presses Ctrl-D. It then closes
the herdr workspace if the agent's pane was its only pane, or only the pane
otherwise, and only if nothing but the shell is left running in it. The worktree and
branch always stay, so the session can be resumed from the dashboard later. A
question, a later turn, a changed process, or no agent showing up within two minutes
leaves the agent open and ends the watch. Nothing exits while no dashboard runs on
that state home: the watch waits, and a dashboard started within the week picks it
up. Two dashboards on one home claim each exit with a compare-and-swap, so only one
sends the key. Reattaching to an existing session ignores the flag along with the
prompt, with a warning, and records nothing. The Scheduled tab lists these watches
with their outcome and an **Open in Collie** link; finished ones are kept for a
month, at most the latest 100.

`--machine <id>|auto|local` starts the run on a worker of this machine's registry
(`machines.json` in the state home, see the Worker machines section of
`references/supervisor.md`) instead of here. `wt` hands it to this machine's dashboard,
`http://127.0.0.1:8765` or `$BABYSIT_DASHBOARD_URL`: with `auto` it first asks `GET
/api/placement` where Auto places the launch, then starts it as the dashboard's **New
task** does (`POST /api/workspace-new` with the worker chosen) and follows that
operation until the workspace is ready, printing its progress and the worker's checkout
on stderr and nothing on stdout. `--exit-when-done` is passed on, so the dashboard
follows the agent there, and so is `--permission-mode auto` (the request field
`permission_mode: "auto"`, which New task otherwise leaves empty). Without `--machine`,
`--docker` means `auto` when the registry has a `docker` `prefer` worker, so Docker work
an agent here starts with `wt` runs on that worker; with no such preference `wt` runs
here as before. A worker takes only what New task starts there: a new branch from a
base, `wt <base> <branch>`, with a prompt, in the worker's own clone of the repository
the local clone's GitHub `upstream` (else `origin`) names. The branch is a simple name
(letters, digits, `.`, `_`, `-`) and must not exist there yet. Under `auto` everything
else runs here, with a note on stderr: issues, pull requests, `--with`, `wt <branch>`
alone, a branch with a `/`, a base a worker cannot name, a clone without a GitHub
remote, and a branch that already exists here, as a branch or under
`~/src/worktrees/<repo>/`, which a worker would only duplicate. A run without a prompt
stays here quietly when only `--docker` chose `auto`. Named outright, a worker refuses
all of these. A run that cannot reach the dashboard fails, naming `--machine local`,
rather than running here; once the dashboard may have taken the launch (an answer cut
short or unreadable, or the operation no longer listed) `wt` says to check the dashboard
before retrying instead. Runs the dashboard makes (any dashboard option) never move, and
on a worker `--machine` is refused unless it is `local` (inside a sandbox, see below). Safehouse leaves the network
and the state home open to agents, so this works from inside their sandbox. The
dashboard's **Docker access** toggle for a running agent still applies only to agents on
this Mac.

Inside an agent's sandbox that cannot write the clone `wt` makes no worktree: it hands
a new task to the controller as a sub-task, and runs nothing itself. Inside a worker's
babysit-bwrap (which names its launch's broker in `BABYSIT_REGISTER_SOCKET`) the request
goes through that broker; inside Safehouse here, when its grants do not cover
`~/src/<repo>/.git` (`wt` asks macOS's sandbox about itself; `WT_SANDBOXED=0` or `1`
decides instead), to `POST /api/workspace-subtask`. With a grant for the clone (this
user's `safe.env` grants `~/src/galaxy`, `~/src/worktrees` and herdr) `wt` works in
Safehouse as it always has. The controller places it, Auto unless
`--machine` names a machine (`local` is refused), and starts it as **New task** does,
always sandboxed, under the sub-task rules of the supervisor reference: the asking
launch's agent and Claude account, Docker only when that launch has it, at most two
levels deep and a few an hour per lineage, a worker's never on this machine. One whose
machine is full, not checked yet, or already running 4 working sub-task agents waits
for room (see [Launches waiting for room](#launches-waiting-for-room)), and `wt` says so
and returns rather than waiting with it. A repository with no clone where the sub-task
lands is cloned there first, as for other new tasks: on a worker under its `src`, on
this machine into `~/src/<name>` or `~/src/<owner>--<name>`. Only
`wt <base> <branch>` with a prompt is handed over; anything else is refused rather than
run here. A sandbox that cannot read the clone, because it is a worker's or because
there is none yet, names the repository as `-r owner/name`. `wt` prints the
controller's progress on stderr; from a worker
it waits up to four minutes for the launch, then says it is still launching there and
not to start it again. The
dashboard shows "Started by …" (the asking agent, its directory, machine and session)
in the operation and on the sub-task's Workspaces row.

The launch also prints a `new:<task-uuid>` handle. From the same worker conversation,
send a follow-up with `wt follow-up new:<task-uuid> -p 'Additional instructions'`
or `wt follow-up new:<task-uuid> -F message.md`. The broker supplies the parent's
identity; the controller accepts messages only for that conversation's recorded
children and delivers through the dashboard's guarded herdr messaging path. The
child must still have a recognized agent in its recorded pane. Pending launches,
exited agents, changed sessions and unrelated tasks are refused; this command does
not resume an exited session. A lost reply may follow delivery, so check the task
before resending. This operation requires an updated broker and controller.

An explicitly requested cross-agent review can be requested from a worker sandbox:
`wt --review --claude --claude-account default -r OWNER/REPO -F BRIEF FULL_COMMIT_SHA
REVIEW_BRANCH` (or select a named account; use `--codex` for the reverse). The request
starts nothing until a signed-in user approves its exact provider, account, machine,
repository, commit, grants and brief in **Scheduled**. Approval requires dashboard
sign-in or an admin key scoped to the endpoint even in report mode; it is unavailable
with auth off. Auto pins the parent worker; another eligible Linux worker can be
explicitly selected. The selected worker must already have the commit and an authenticated
provider account. The controller launches a separate sandbox with only that
provider/account; the asking worker gains no credentials. Ordinary subtasks keep
their existing restrictions. Host re-login does not alter an existing sandbox. See
[the sandbox guidance](references/supervisor.md#sub-tasks-from-a-sandbox). On Linux,
save reports in `$BABYSIT_ARTIFACT_DIR` for persistence on the worker host;
`~/src/agent-artefacts/outbox` is a link to it.

Warnings and errors are prefixed `wt:`, `wti:` or `wtpr:`. `tests/test_wt.py` covers
the planning code without processes and the whole tool against temporary
repositories with fake `gh`, `herdr`, `tmux`, `cmux` and agent executables.

## Issue workspace actions

The **Actions** column on the Issues tab offers the same open, reopen, focus, copy,
create and clone-and-create actions as the PR tab, through the same dialog and the
same `POST /api/workspace-action` endpoint. Requests carry the issue's GraphQL `id`;
GraphQL node ids are globally unique, so the server dispatches on the id and needs no
separate kind parameter. `GET /api/workspaces` returns an `issues` map beside `prs`,
keyed by id, with the same `matches`, `suggestions`, `clones`, `preferred_clone`,
`destination` and `operation` fields. One local inventory scan serves both tabs and
refreshes every 15 seconds while either tab is visible.

An issue's workspaces are checkouts that match one of these rules:

- a saved association or a watcher job bound to the canonical issue URL, as for PRs;
- a checkout whose branch is `issue-<number>` or `issue-<number>-…` (what `wti`
  creates) in a clone of the issue's repository; the same branch name in another
  repository is listed only as an unverified suggestion;
- a checkout carrying the verified head of one of the issue's **linked PRs** (the
  existing PR rule: upstream or branch plus the PR head commit). These count as the
  issue's workspace and are labelled **via PR #n** in the Actions cell and chooser.

**Create workspace** for an issue requires a task and an agent, exactly like PRs,
and needs no head metadata. The adapter runs the same helper as `wti` with
`--codex|--claude --no-focus --name <name> --repo-path <clone> --worktree-root
<root> --prompt-file <file> <issue-url>`. The worktree and branch name is `wti`'s
own default, `issue-<number>-<title-slug>` (or `issue-<number>` when the title yields
no slug), with a numeric suffix for collisions; the branch starts from the clone's
`origin/HEAD`, so no upstream check applies. The prompt file contains the task and
`Issue: <canonical URL>`. Associations, operations and logs share
`pr-workspaces.sqlite`; the `pr` column keeps its name and stores both kinds of id.

## Cron jobs

The **Cron jobs** tab (`#cron`) runs agent tasks and shell commands on a schedule.
Choose **New job**, give it a name, a frequency and a time limit, and choose what it
runs: an agent task or a shell command. A frequency is either an interval
(every N minutes, hours or days, counted from when the schedule was saved) or a
five-field cron expression such as `*/15 * * * *`, `0 9 * * mon-fri` or `@daily`.
Cron expressions use the dashboard host's local time; when both day of month and day
of week are restricted, either one matching is enough, as in Vixie cron. Saving shows
the next three run times.

An **agent task** has a repository and local clone, a branch, an optional base branch,
the agent (Codex or Claude) with optional model, reasoning effort and Claude account,
the Docker sandbox switch, a switch to run outside Safehouse (below), and a prompt, as
in **New task**. The job owns one workspace: the worktree for its branch under
`~/src/worktrees/<repo>`, made from the base branch (or the clone's current commit) on
the first run, or wherever that branch is already checked out, though never the clone's own checkout. Each agent job needs its
own branch. Every run works there, so changes and notes carry over from one
run to the next. A run that left the checkout on another branch, say one it opened a
pull request from, is switched back to the job's branch when the next run starts;
uncommitted changes on that branch stop the run instead. A run opens the checkout's herdr workspace, splits a new pane and
starts a fresh agent session with the prompt, through your shell's agent wrappers
(Safehouse, Claude accounts) like other launches. As with **Start later** tasks, the
agent is asked to end with a marker once the task is finished; the dashboard then
exits it, keeps its final response as the run's output, and closes the pane. The run
lists **Open in Collie**, **Diff** and **Transcript** for the session. An agent that stops
to ask a question, that is still working at the job's time limit, or that cannot be
identified is left open in Collie and the run **Needs attention**; the job skips its
runs until no agent is open in its workspace. An agent that finished but could not be
exited by the time limit is reported with the time it finished and the reason, for
example a pane too short to show the agent's composer. Agents keep running when the dashboard
restarts, and the restarted dashboard keeps following them.

With a machine registry (`--home/machines.json`, see `references/supervisor.md`), an
agent task also has a **Machine**: **Auto** (resolved once when the job is saved, and
kept; Auto keeps a job on this machine, which has its clone, until it is full, except
that a job allowed Docker goes to the registry's `docker` `prefer` worker when that
worker can take it, which the dialog's Auto note says before the job is saved), this
machine, or a worker. Nothing checks the worker's clone when the job is saved; a run
there without one fails, naming it. A job on a
worker works in that worker's clone, `<src>/<repo name>` from its registry entry, which
must be a clone of the job's repository (one of its remotes names it), and
everything a run does happens there: the probe makes the checkout with the worker's own
hardened Git (its one fetch is the job's GitHub repository, with the worker's own `gh`
login), the prompt is staged in `~/.local/state/babysit-pr/cron-prompts/` there (a folder
babysit-bwrap never grants, and refused unless only that user can write it), and the agent
is typed into a pane of the worker's herdr workspace through its own sandbox (Safehouse
on a Mac, `babysit-bwrap` from its `babysit_root` on Linux, with signing allowed when the
worker has the `gpg` label). Such a job always runs in its sandbox and cannot be a shell
command. The dashboard looks at the run every minute, in the background so a slow worker
never delays other jobs, and follows the agent as it does a local one, through the
worker's herdr and with its transcript read there: the session whose first prompt is
the run's brief is followed, and once it confirms the task and stays idle its final
response is kept, the agent is exited and its pane closed. One that leaves its pane
without confirming, is still working at the time limit, or whose worker has not
answered for 30 looks in a row needs attention. **Open in Collie** links the worker's Collie when its registry entry has a
`collie_url`, or this machine's Collie crew when it has a `collie_host`; otherwise the
run says **Collie unavailable for <label>**.

A job whose prompt uses a personal skill (`/merge-forward`, `/wt-task`) needs it on the
worker too. List those skills in the worker's `"skills"` in `machines.json`: before each
run, and every other launch there, the dashboard compares the worker's copies with the skill in this
machine's chezmoi source (`~/.claude/skills/<name>` or `~/.codex/skills/<name>` there, as
`chezmoi archive` renders it) and installs what differs into every Claude account,
the default Claude configuration, Codex and agy (`~/.gemini/config/skills`) there. A run whose skills cannot be synced
fails with the reason instead of starting without them (a launch you start yourself goes
ahead with a warning). Skills the sync did not install are left alone, and a skill
edited in place reaches workers only once it is in the chezmoi source (`chezmoi re-add`). See Skills on workers in `references/supervisor.md`.

Your agent instructions and small helpers are kept the same way. A worker's copies
differ from this machine's (they leave out Mac-only tooling), so they live in the chezmoi
source at the target `~/.config/babysit-pr/worker-home/`, laid out as the worker's home:
`.claude/CLAUDE.md`, `.codex/AGENTS.md`, `.gemini/GEMINI.md` and `.local/bin/<name>`. List the ones a worker
gets in its `"home_files"` in `machines.json`, for example
`[".claude/CLAUDE.md", ".codex/AGENTS.md", ".local/bin/artefact-share"]`; no other paths
are accepted. At the same moments as skills, the dashboard installs what differs:
`CLAUDE.md` into `~/.claude` and every `~/.claude/accounts/<name>`, `AGENTS.md` into
Codex's home, `GEMINI.md` into `~/.gemini` (agy's global rules), helpers into `~/.local/bin`. A file of the same name you made or edited
by hand there is replaced, after its content is kept under
`~/.local/state/babysit-pr/home-files-saved/` there; a link or a folder in its place is
left alone and reported. Helper names that would shadow a tool (`git`, `bash`, `claude`
and others) are refused. A launch whose own
instructions or a helper cannot be synced follows the skills' rule. See Home files on
workers in `references/supervisor.md`.

**Run outside Safehouse (can write anywhere)**, off by default, is for jobs that
orchestrate work in other repositories, for example by making worktrees in other
clones with `wt`, which Safehouse blocks because it grants writes to the job's own
checkout only. The run then types `command claude --dangerously-skip-permissions …` or
`command codex --dangerously-bypass-approvals-and-sandbox …`, which skips the shell's
`claude`/`codex` functions and so Safehouse, while still running without permission
prompts. The agent can then change any file you can, so only enable it for prompts you
trust. It cannot be combined with Docker access, which is a Safehouse setting. Agents
that such a job starts with `wt` are typed into new multiplexer panes whose shells
come from the multiplexer's server, not from the job's agent, so they run through the
usual wrappers and stay in Safehouse. The job's summary shows **Outside Safehouse**.
Jobs saved before this option existed keep running in Safehouse. A session from such a
job that you resume or answer from the dashboard is started through the wrappers again,
so it continues inside Safehouse. Each run records whether it ran outside Safehouse.

**Other clones it may add worktrees to** is the narrower choice for a job that only
needs `wt` or `wtpr` to make checkouts in other repositories, such as a review job
that starts reviewers in several clones. The agent stays in Safehouse, and each run
grants it the git directory (`<clone>/.git`) of every chosen clone, up to 8, by
extending `SAFEHOUSE_ADD_DIRS` through a staged file as `wt --with` does. That is
enough to fetch and add worktrees there, because the worktrees themselves go under
`~/src/worktrees`, which `safe.env` already makes writable; the clones' working trees
stay read-only. `wt -r <owner>/<name>` looks for the clone at `~/src/<name>`, so choose
clones whose folder is named after their repository. The grant includes each clone's
`hooks/` and `config`, which run outside the sandbox the next time you use git there;
an agent could also point a clone's remotes elsewhere, which changes the repository
the dashboard lists it under. A chosen clone whose `.git` is not a real directory is
refused when saving, and fails a run before anything is opened. The list is refused for jobs
outside Safehouse, which can already write every clone, and for jobs on workers; it
keeps Auto placement on this machine. Each run records the clones it was set to
grant. A session you resume or answer from the dashboard, or an agent restarted for
Docker, is started without these grants.

Commands run as you, through your login shell (`$SHELL -lc`, so your usual `PATH`
applies even under launchd), with stdin closed and `BABYSIT_CRON_JOB` and
`BABYSIT_CRON_RUN` set. Stdout and stderr are kept together per run, up to 512 KiB;
longer output is counted and dropped. A run that exceeds its time limit, or that you
**Stop**, is sent SIGTERM with its whole process group; anything still running when the
shell exits, or five seconds later, is killed. Processes a command leaves running in
the background are stopped when its run ends; use `launchd` or similar for anything
that should outlive the run. Commands inherit the dashboard's environment, including
`GH_TOKEN` when the dashboard has one.

Select a job to see its schedule, command and up to 20 recent runs: start time,
whether it was scheduled or started with **Run now**, duration, and result (exit
status or signal). Selecting a run shows its output, which follows along live while
the job runs. The 50 most recent runs of each job are kept with their output. The tab
counts jobs whose latest run failed.

Once you have dealt with a latest run that failed, was interrupted or **Needs
attention**, **Dismiss** marks it as dealt with: the job no longer counts as failing
or appears on **Needs you**, and the run keeps its result in the history, shown as
dismissed. Only the job's latest run can be dismissed, so the next run that fails or
needs attention is reported again. Dismissing changes nothing else: an agent left open
in Collie stays open, and the job keeps skipping its runs until no agent is open in
its workspace. Cron rows on **Needs you** offer the same **Dismiss**.

Jobs run only while the dashboard process runs. A job never overlaps itself: a run
due while the previous one is still going is recorded as skipped. A run that came due
while the dashboard was stopped starts once when it returns, up to a day late; later
than that it is recorded as missed. **Pause** stops scheduled runs without deleting
the job, and **Resume** continues from the current time instead of replaying what was
missed. Interval schedules are exact durations, so a daily interval shifts by an hour
across a daylight-saving change; use a cron expression for a fixed time of day. Like
Vixie cron, a schedule that runs every hour also runs in the hour repeated when clocks
go back, while a fixed-hour schedule runs once. Stopping the dashboard (including a
`launchctl kickstart -k` restart) stops running jobs and records them as interrupted.
Only one dashboard process runs the jobs of a state directory; another one started
over the same directory shows them without running them.

Jobs and run history are stored in `cron.sqlite` and output in `cron-logs/` under the
state directory, both private to your user. Anyone who can use the dashboard can run
commands as you through this tab, just as they can launch agents. `--allow-host`
checks a Host header that `tailscale serve` passes through from the client; it says
nothing about which device is asking. Limit the service to devices you trust in the
tailnet policy, record each worker's `tailnet_ip` so the dashboard keeps it to its
worker API, and consider `--require-tailscale-user` to refuse every tagged node (see
the supervisor reference).

## Building the dashboard's libraries

The dashboard's own scripts are served as written, but the npm packages they use have to be built, which needs Node.js 22.13+ and npm on the machine the dashboard runs on. It happens by itself: the dashboard builds them in the background when it starts, if `package-lock.json` or the build script changed since the last time, and `make deploy` builds them before it restarts anything. The packages are installed in a temporary directory, not in the checkout. If the build fails, the dashboard says so in its log and runs with the libraries it has, or shows transcripts as plain text if it has none. To build by hand:

```sh
python3 scripts/build_dashboard.py
```

## GitHub credentials and prompts

Every `gh` process normally reads its token back from the system keyring, which on macOS means waiting on the login Keychain; pinentry-mac fetches the GPG signing passphrase from that same Keychain. A polling supervisor and dashboard start many `gh` processes at once, and one stalled keyring read used to leave dozens of them parked there, with your own `gh` and `git commit` queued behind them. The supervisor and dashboard therefore resolve the token once per process with `gh auth token`, hand it to each `gh` and `git` child through `GH_TOKEN` (so the keyring is never opened again), re-read it only when GitHub answers 401 or after six hours, and run at most four `gh` processes at a time per Python process. Children also get `GH_PROMPT_DISABLED`, `GH_NO_UPDATE_NOTIFIER`, `GIT_TERMINAL_PROMPT=0`, and `GCM_INTERACTIVE=never`, so an unattended command fails instead of waiting for a terminal or a dialog. When no token can be read, no `gh` process is started at all: `gh` would otherwise fall back to unauthenticated requests, still opening the keyring each time and burning the per-IP rate limit. The dashboard and watcher instead report why (`gh auth token` output) and retry after a minute. A launchd service or sandbox cannot answer Keychain prompts, so `gh auth token` fails there with "no oauth token found"; run `gh auth login --insecure-storage` (the token then lives in `~/.config/gh/hosts.yml`, mode 0600) or provide `GH_TOKEN` in that service's environment. The token stays in memory and child environments only; it is never written to state files or logs. Repair agents receive the non-interactive settings but not the token: they authenticate the same way your interactive sessions do. To give the babysitter a token of its own, save a classic personal access token (scopes `repo`, `read:org` and `notifications`; the notifications API does not accept fine-grained tokens) in `~/.config/babysit-pr/github-token` with mode 0600: the supervisor and dashboard then use it instead of your `gh` login, so it can carry fewer scopes and replacing it touches no other device. A token file that is unreadable or holds no token is reported rather than replaced by your `gh` login. Set `GH_TOKEN` yourself to skip the lookup entirely.

## Development

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), Node.js 22.13+, npm, Git, zsh (only to syntax-check the Safehouse launcher and as the fake herdr pane shell in tests; the worktree helper itself is plain Python), and bash (to check and dry-run the Linux `babysit-bwrap` wrapper). Python and Node dependencies are pinned in `pyproject.toml`/`uv.lock` and `package.json`/`package-lock.json`. No agent credentials or running herdr server are needed for tests.

Run every local check through tox:

```sh
uv run --locked tox
```

Tox uses `tox-uv` to create isolated Python environments from `uv.lock`. It also
runs `npm ci` from `package-lock.json` and installs the pinned Chromium build.
No separate manual dependency installation is needed beyond uv, Node/npm, Git,
and zsh. The first run requires downloads; subsequent runs reuse tool caches.

The default environments are `lint`, `format`, `types`, `skill`, `frontend`,
`unit`, and `browser`; both test environments spread tests over all CPU cores
with pytest-xdist (pass `-- -n 0` to run serially). To run independent
environments concurrently:

```sh
uv run --locked tox run-parallel
```

Tox runs Ruff lint/format checks, mypy across the Python runtime and development
scripts, ESLint, Prettier, zsh syntax checking, the repository-local skill
validator, the Node interaction test, and pytest including real Chromium tests.
Mypy checks unannotated function bodies; this is gradual typing, not strict typing
of every JSON payload. GitHub Actions runs the default environments on pushes to `main` and on pull requests.

Apply formatting and safe lint fixes through the separate opt-in environment:

```sh
uv run --locked tox -e fix
```

For a targeted rerun, select a tox environment, for example
`uv run --locked tox -e types` or `uv run --locked tox -e browser`.

Browser tests use a real Chromium process and a real HTTP server backed by a temporary SQLite queue. They cover comment text rendering, explicit feedback approval, stale approval rejection, cancellation/history, cleanup indicators, and mobile layout. They never start the production watcher or a coding agent. Other integration tests use fake GitHub/agent executables and temporary worktrees, and exercise timeouts, process ownership, and restart recovery.

Coverage is opt-in and not part of the default run or CI: `uv run --locked tox -e coverage` runs every test under coverage, including Python branches and instrumented child Python processes. It writes a terminal summary, HTML at `reports/coverage/index.html`, and XML at `reports/coverage.xml`. The combined Python line/branch coverage gate is 75%. Reports and browser failure artifacts are ignored by Git. JavaScript behavior is exercised by browser and Node tests; the coverage percentage measures Python only.

The Safehouse launcher matches this user's installed configuration. Tests check its command construction, but do not require Safehouse or claim to test macOS sandbox enforcement on every machine. The Linux `babysit-bwrap` wrapper is checked through its `--print-argv` dry run everywhere; its enforcement tests run only on Linux with a working `bwrap`.

## CI details and automatic failure logs

Click a PR's CI badge to see failing checks first, including workflow/matrix job
names, pending and cancelled checks, and links to each job. Ctrl/Cmd-click still
opens GitHub directly. Expand **Reported failure details** on a failing check to
read its published summary and annotations, including test names where the CI
provider reports them. Expand **Downloaded test log** to see detected failing tests,
failed steps, and continuously scrolling output from the background log cache. Test name extraction
recognizes pytest and unittest summaries; other output is available as plain text.
The job link always opens the original CI provider.

Regular PR polling is unchanged. Opening details requests only that PR's check
metadata, with at most three GraphQL pages of 100 checks. Failure summaries and
up to 20 annotations load only when expanded. Large results are visibly marked as
incomplete. A separate background worker automatically collects failing Actions
job logs, even when the browser is closed.

The shared cache is keyed by account, PR and head commit, lasts five minutes and
survives dashboard restarts in the private `pr-ci-cache.json` state file. Requests
for the same data share one worker; at most two CI requests run concurrently, and
only the latest 128 cache entries are retained. Failures are cached for one minute
to avoid repeated rate-limit/authentication requests. Detail loading stops when
its dialog closes, and the browser makes no requests while the page is hidden. Open dialogs
do not keep polling GitHub after loading. A new head commit uses a new cache key;
a head change during pagination is rejected rather than mixing results.

`GET /api/pr-ci?id=<known-pr-id>` and the optional `check=<known-failing-check-id>`
use the dashboard's existing host and cross-site protections. The implementation
uses GitHub's [check runs and annotations](https://docs.github.com/en/graphql/reference/checks)
and [status rollups](https://docs.github.com/en/graphql/reference/commits).

The background worker uses the existing five-minute PR overview poll. It shares
CI metadata with the details cache and starts at most **12 PR check refreshes per
hour**, revisiting each unchanged failing PR at most hourly. Each refresh has the
same three-page limit. One worker downloads at most **20 failed-job logs per hour**,
including failed attempts; each attempt first reads that job's metadata. These
rolling limits persist across restarts. Large backlogs fill gradually, with at most
500 pending jobs. On-demand check metadata and annotations keep their existing
separate limits; opening a cached log causes no GitHub requests.

Only failed GitHub Actions jobs with matching repository, run, check and commit
identities are downloaded. The collector requests an
[individual job's plain-text log](https://docs.github.com/en/rest/actions/workflow-jobs#download-job-logs-for-a-workflow-run),
never workflow archives or artifacts. Each download stops after **8 MiB** or 90
seconds; capped output is marked incomplete. Logs are compressed in the private
`ci-job-logs/` state directory, with status and request budgets in `pr-ci-logs.sqlite`.
Logs expire after **seven days**, with a maximum of **200 cached jobs / 128 MiB
compressed**. Evictions are remembered until expiry to avoid repeated downloads.
Failed downloads retry at most twice, at least an hour apart. New job IDs from
reruns get their own cache entries; queued work for superseded PR heads is skipped.
A process lock prevents two dashboard instances sharing state from downloading
in parallel, and interrupted downloads are recovered on restart. This collector
never starts agents, changes workspaces, or registers watches.

`GET /api/pr-ci-log?id=<known-pr-id>&check=<known-failing-check-id>` reads status and
bounded failure excerpts. Adding `download=1` returns the cached plain-text log.
Both use the existing host/cross-site protections and resolve jobs only from the
PR's current cached checks. Non-Actions providers remain accessible through their
job links.

Expanding **Downloaded test log** opens a single scrolling log view. It loads the
first cached page automatically and appends more as you approach the bottom,
keeping earlier output and your scroll position. There are no page controls,
view switches or download links. Output remains plain text with terminal color
escapes removed. Short pages fill the viewport automatically; only one request
runs at a time. Loading pauses when the log is collapsed or the page is hidden,
and closing the modal cancels pending reads. Failed reads keep the loaded output
and retry automatically, up to three attempts; reopening the log allows another
try. The end of the cached output is clearly marked.

`GET /api/pr-ci-log?id=<known-pr-id>&check=<known-failing-check-id>&page=1` returns a
numbered page from the same compressed local cache. Pages contain at most 65,536
characters, prefer complete lines, and split very long lines without skipping
content. Invalid page numbers and unrecognized checks are rejected with the same
host/cross-site protections as other log reads. Paging never fetches GitHub logs
again. The existing 8 MiB collection limit remains visible for incomplete cached
logs; the original job link still provides output beyond that limit.

## Changes since your last visit

The PR overview highlights **New** PRs and **Updated** rows compared with your
previous visit in this browser. Changed CI, review approval, draft status,
repository, title, author, roles and head commit are highlighted in their columns;
other activity is marked in Last updated. Labels explain the highlighted fields.
The count follows the current filters. Highlights stay visible through refreshes,
sorting and filtering for the rest of the visit; reloading starts a new visit.

Only shown rows count as seen. A PR hidden by search or filters, or below the rows
loaded so far, keeps the values saved when you last saw it, so its changes are still
highlighted next visit; a new PR joins the saved snapshot once shown. **Show more**
and scrolling count the rows they add.

The first visit establishes a baseline of every listed PR. Snapshots are saved in
browser local storage, separately for each GitHub account and dashboard origin, only
while the PR tab is visible. Opening the Watcher tab alone does not mark PRs as
seen. Failed or in-progress syncs do not overwrite the last saved snapshot, and an
older tab cannot replace a newer snapshot. If browser storage is unavailable,
comparisons still work during the current visit. This uses the existing overview
data and adds no server storage or GitHub requests. Closed PRs leave the overview
unless they are included by the **Mentioned** search.

An opt-in [workspace overview experiment](references/workspaces.md) adds a separate dashboard tab listing your local worktrees and herdr workspaces, the pull request or issue each one belongs to, whether that item is still open or already closed or merged, and the agents running in it. Selected workspaces can be cleaned up in batches: idle agents are asked to exit, the herdr workspace is closed, the worktree is removed, and the local branch is deleted when no commit can be lost. Uncommitted changes, commits only that branch has, and working agents are shown as blockers and skipped unless you override them per row in the confirmation dialog; a checkout an unfinished watch is using is never removed at all (watches marked `closed` or `stopped` no longer protect it), and a clone's own checkout only ever has its herdr workspace closed. Enable it with `{"enabled": true}` in `experiments/workspaces/config.json` under the dashboard state directory, then restart the dashboard; delete that configuration or set `enabled` to `false` to disable it. It has isolated scanning, cache, and errors, and everything is revalidated immediately before removal.

An opt-in [upstream test overview experiment](references/upstream-tests.md) adds a separate dashboard tab for confirmed failing tests on Galaxy dev and currently supported release branches, with grouping by test or branch/workflow. Enable it with `{"enabled": true}` in `experiments/upstream-tests/config.json` under the dashboard state directory, then restart the dashboard; delete that configuration or set `enabled` to `false` to disable it. It has isolated collection, cache, and errors. The first adapter reads pytest-html 4 reports from Galaxy-style test artifacts; missing, expired, unsupported, or oversized reports are labeled incomplete, not counted as failing tests. Collection uses bounded recent runs and does not imply complete branch coverage.

An opt-in [Sentry overview experiment](references/sentry.md) adds a dashboard tab with recent Sentry issues from mapped projects. The same error on several servers is grouped into one row and ranked by an explained severity score. Each group offers **Handle**, which starts a Codex or Claude agent in a new `sentry-<short id>` worktree (Claude gets a private Sentry MCP config for that launch only), and **Publish to GitHub**, which creates an issue only after an LLM sanitizer, a fixed pattern check and your review, then writes the link back to Sentry. Optional LLM triage runs in the supervisor, capped per day and paused when the remaining Claude quota drops below a set percentage. Enable it in `experiments/sentry/config.json` under the dashboard state directory with a `0600` token file, then restart the dashboard.

An opt-in [dufs integration](references/artefacts.md) adds an **Artefacts** tab to the workspace viewer, beside Diff, Transcript and Terminal. It lists the files the workspace's agents left on a [dufs](https://github.com/sigoden/dufs) file share (the links they handed over, and the files they wrote or copied there), each with its size, age, a thumbnail for images, a link that opens it on the share and the transcript entry that named it. Enable it in `experiments/artefacts/config.json` under the dashboard state directory with the share's `url`, then restart the dashboard. Replies in the Transcript tab show the share's images in place.

An opt-in [MCP Apps host](references/mcp-apps.md) opens the interactive view of an MCP tool under its call in the Transcript tab. List the servers in `experiments/mcp-apps/config.json`, start the dashboard with `--extra apps`, and restart it.
