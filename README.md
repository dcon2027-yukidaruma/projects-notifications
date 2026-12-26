# Projects Notifications

Python service components for GitHub Projects notifications, weekly summaries,
directory-based mentions, deadline reminders and creation-only Urgent alerts.

This private repository uses synthetic deployment identifiers and fixtures. It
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

## Urgent alerts

The actual launcher composes the Urgent component with `enabled: false` by
default. The current production polling composition has no trusted creation-time
producer, so enabling JSON alone holds this feature without sending alerts.
No real everyone alert or production activation is claimed.

Priority may be a native IssueFieldSingleSelect linked through a Project field.
An empty Project wrapper options list does not establish that Priority is absent.
The reader supports both legacy Project options and native Issue field values,
and validates their exact definition and option identities separately.
Neither a current Urgent value, Issue body text nor equal API timestamps proves
the Priority selected when content was created.

A future trusted producer must establish initial Urgent at creation. First
observation is a baseline with no historical alerts. Only new Project items with
new underlying content and an authoritative future creation witness can queue.
Priority edits, re-additions, duplicates, late evidence and restarts cannot turn
historical content into a creation alert. The dedicated everyone route requires
verified identity, destination, effective permissions and a durable owned claim.
Ordinary notifications retain their existing mention restrictions.

Ambiguous sends remain unknown and are never blindly resent. Existing delivery
receipts, directory exclusions, freshness guards, weekly boundaries and deadline
state must be retained during deployment. See [deployment notes](deploy/README.md).
The [root rollout tool](deploy/OPERATIONS.md) automates the disabled candidate's
verification, service switch and rollback; it does not supply creation evidence.
