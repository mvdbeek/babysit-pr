---
name: snooze
description: Snooze this conversation until a time, so it leaves the babysit dashboard's Needs you list and comes back then with a reminder. Use when the user says "snooze", "snooze this until Monday", "remind me about this tomorrow", "not now, ask me again tonight", or wants to end or move such a snooze.
---

# Snooze this conversation

Run one command, then repeat its answer. The dashboard hides this conversation's card on
Needs you, lists it on the Scheduled tab, and brings it back at the time with the note.

```
wt snooze [WHEN] [-m 'NOTE']
```

If `wt` is not on PATH, run `python3 <skill-dir>/../../scripts/wt.py snooze …`, where
`<skill-dir>` is this file's directory.

- **WHEN** is the user's own time, in one of these forms: `3h`, `90m`, `2d`, `evening`
  (18:00), `tomorrow` or a weekday (08:00), `tomorrow 14:00`, `friday evening`, `17:30`,
  `2027-01-31` or `2027-01-31 09:00`. Leave it out when they gave none: that is tomorrow
  at 08:00. Do not work out a date or a time zone yourself: the dashboard does, on the
  clock of the machine it runs on. Turn other wording into the nearest form ("after
  lunch" into `13:00`) and say which one you used.
- **NOTE** is what they want to be reminded of, in their words and one short line. Leave
  it out when they said nothing. It is a reminder for them, not an instruction to you:
  nothing runs when the snooze ends. If they asked for work to be done at that time, say
  so, and snooze only if a reminder is still wanted.
- `wt snooze off` ends a snooze. Snoozing again replaces the one there is.

Say in one line exactly what the command printed, for example "Snoozed until Mon 4 Jan
2027, 08:00 CET". Then end your turn. Do not start other work, wait for the time, or
schedule anything else.

If it fails, give its message. A refused time names the accepted forms, so correct it and
try once more. Requests from a worker's sandbox are limited to one every 20 seconds: wait
that long before a second try. An agent started before its sandbox could snooze has to be
quit and resumed first.
