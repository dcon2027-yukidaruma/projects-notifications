# Projects Notifications

Python service components for GitHub Projects notifications, weekly summaries,
directory-based mentions, deadline reminders and creation-only Urgent alerts.

This repository uses synthetic deployment identifiers and fixtures. It
contains the reviewed current launcher/runtime, including repository-scoped
comment collection, and its offline integration tests. Real deployment mappings,
credentials, directories, state and operational records are kept separately.
These synthetic source snapshots are not ready-to-use production configuration.
The vendored websocket-client dependency retains its upstream license.

## Tests

Python 3.11+:

```sh
python -B run_tests.py
```

This runs source, weekly, actual launcher/runtime and fake deployment regression
suites, followed by an offline entrypoint check. It uses fake APIs and temporary state; it does not
post messages or require credentials. Platform-specific tests report skips.
Manifests pin the exact imported source/runtime bytes; Git preserves those bytes.

CI runs Ruff lint and format checks, then three independent coverage jobs over
the same complete first-party application: unit/component regression,
integration and E2E. Each job must cover at least 80% of executable lines. Branch
coverage is also reported separately. Only test code and the unchanged vendored
dependency are omitted. Child Python processes are measured; reports from
different categories are never combined. The E2E suite runs the production
launcher, operator commands and full-app consecutive release/rollback flows
against temporary private files, real SQLite, fake remote APIs and fake systemd.

Only a successful push to main publishes a SHA-addressed release with a GitHub
build-provenance attestation. PR jobs use hosted runners, read-only permissions
and no production secrets or VM access. See [pull deployment](deploy/PULL-CD.md)
for the one-time VM bootstrap and safe repeat updates.

## Urgent alerts

The ordinary collector reconciles the Project index with reverse Project
memberships of Issues in the approved repository. The repository slug uses the
same private binding as the comment collector. It exhausts both Issue pages and
each Issue's membership pages, includes open/closed and archived membership, and
directly retrieves missing items with the canonical field selection. Project,
Issue and archive identities must agree. Counts, duplicate identities, cursor
loops, partial errors or changes between two complete reads hold the entire poll.
This supplements the index for approved-repository Issues; other repositories,
Pull Requests and Draft Issues still depend on the Project index.

Rediscovery does not override existing Urgent first-observation and creation-age
guards. Existing receipt databases and restored baselines must survive bootstrap;
recovery ledgers or private recovery payloads are never shipped in this public
repository. See GitHub's [Issue projectItems reference](https://docs.github.com/en/graphql/reference/issues#issue)
for the paginated reverse-membership API and archived-item option.

The actual launcher supports `mode: new_task_event`. At the instant the ordinary
bot generates a new task-added event, its same stable snapshot determines whether
native Priority is Urgent. That decision and the normal event commit together.
Input during task creation before that first poll is included. A later upgrade
after the first event never creates an alert. No creation-time timestamp equality
or external webhook is required for this mode.

Priority may be a native IssueFieldSingleSelect linked through a Project field.
An empty Project wrapper options list does not establish that Priority is absent.
The reader supports both legacy Project options and native Issue field values,
and validates their exact definition and option identities separately.
Issue body text is never interpreted as Priority.

Initial baselines, previously seen item/content identities, imported Issues created
before activation or the previous successful Project poll, creations during a
process stop, and long polling gaps cannot generate everyone alerts. The frozen
decision is never recomputed from later Priority values. General-channel delivery
waits for the matching progress-channel event's confirmed sent receipt. Pending or
unknown ordinary delivery cannot trigger it. Re-additions and retries cannot
duplicate an alert. First-event non-Urgent decisions remain final.

Default configuration remains disabled. The rollout tool's explicit
`--enable-urgent` selects a separately supplied private native-field profile and
verifies application/bot/guild/channel identities plus effective everyone rights
with POST disabled before switching. It never grants permissions. Ordinary
notifications retain their existing mention restrictions. Real activation and
everyone delivery are not claimed by offline tests.

Ambiguous sends remain unknown and are never blindly resent. Existing delivery
receipts, directory exclusions, freshness guards, weekly boundaries and deadline
state must be retained during deployment. See [deployment notes](deploy/README.md).
The [root rollout tool](deploy/OPERATIONS.md) automates staged validation, optional
event-mode activation, the service switch and receipt-preserving rollback.
