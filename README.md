# Projects Notifications

Python components for a GitHub Projects → Discord notification service, including
change journaling, weekly summaries, directory-based mention guards, deadline
reminders, and a creation-only urgent-alert component.

This private repository starts with a **new, inspected history**. The imported core
and tests use synthetic deployment identifiers and fixtures. It contains no member
directory, real channel/guild IDs, credentials, environment files, databases, logs,
or prior deployment history. Visibility is private because the complete runtime
and its publication rights have not yet been reviewed.

## Status

- Core source and synthetic tests are version-controlled here.
- The latest production launcher/runtime has **not** been imported: access to its
  current artifact must be restored and verified first. Do not deploy an older
  runtime in its place. In particular, preserve the repository-scoped comment
  collection fix from the current running version.
- `urgent/urgent_alerts.py` is a dependency-injected component with mock tests. It
  is **not connected to production**, and no real everyone alert has been tested.
- A trusted creation-time witness is required. A polling snapshot alone cannot
  prove that a task was Urgent when it was created. Equal second-resolution API
  timestamps are not treated as that proof. The current integration must supply
  a verified creation producer before enabling this feature.
- A uniquely verified `Priority` / `Urgent` option, exact destination identity and
  effective mention-everyone permission are mandatory. Missing definitions hold
  alerts rather than guessing an ID or editing a Project's workflow.

## Tests

Python 3.11+; standard library only for these components.

```sh
python -B run_tests.py
```

The report distinguishes optional runtime-dependent tests that cannot run until
the reviewed current runtime artifact is available. All tests use temporary state
and fake APIs; they do not post to Discord or modify GitHub.

## Urgent alert behavior

The first successful observation establishes a baseline with no historical alerts.
Only a new item with new underlying content, created after activation and carrying
a verified initial Urgent witness, can be queued. Later priority changes, edits,
re-added items/content, duplicate witnesses, restart and replay cannot become new
everyone notifications. Insufficient or late creation evidence is suppressed.

The general-channel payload is a fixed `@everyone` plus a short bounded embed.
Everyone is explicitly allowed on this dedicated path only; user/role/reply mentions
are disabled. External task titles cannot add another parsed mention. Ordinary
notifications must retain their existing no-everyone policy.

Latest Project qualification and destination/permission checks precede the durable
POST claim. An ambiguous send, timeout, HTTP failure or unconfirmed receipt remains
unknown and is not automatically resent. Existing change/weekly/reminder ledgers
must remain separate and must never be reset to introduce this feature.

See [deployment notes](deploy/README.md) for the outstanding integration gates.
