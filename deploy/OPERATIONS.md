# Disabled-candidate rollout

`urgent_deploy.py` provides stage, deploy and rollback using the existing Linux
user service and credentials. It creates no account, OAuth grant, token or
webhook. It refuses an active Urgent configuration, a changed base release,
unknown layout, archive tampering and a changed config at switch/rollback time.

On the authorized VM, as root, using the existing service owner (not root):

```sh
python3 urgent_deploy.py deploy --user SERVICE_OWNER --archive /private/path/urgent-integration.zip --sha256 VERIFIED_ZIP_SHA256
```

`--user` may be omitted only when exactly one existing service-owner layout is
found. Ambiguous layouts stop; no account or credential is created.

This one command extracts privately, verifies manifests and the exact live base,
installs immutable candidates, runs all source/runtime/weekly tests and offline
checks, then runs a transient systemd job with the service's existing EnvironmentFile
and `--verify-connection` (POST disabled). Only after that does it stop the Projects
service, acquire the existing run.lock, back up config and all existing SQLite
databases, and replace code pointers/config. Urgent remains disabled. All other
config keys and delivery data are preserved. It restarts and observes a successful
normal poll on the new revision; timeout is seven minutes. Existing scheduled
ordinary/weekly/reminder notifications may run naturally after restart.

For inspection without a switch, replace `deploy` with `stage`. Stage validates
archive and live base only; deploy performs Linux tests and nonposting validation.
The result prints a private operation-directory path. Test logs and backup/receipt
files remain there with restrictive permissions. Output never includes credentials,
config values or DB contents. The new receipt records whether deployment verified
or restored code/config after a failure. A concurrent operator edit causes a hold.

Explicit rollback, using the operation path printed by deployment:

```sh
python3 urgent_deploy.py rollback --user SERVICE_OWNER --operation /home/SERVICE_OWNER/.local/share/dcon-projects-runtime/operations/OPERATION
```

Rollback rejects later code/config changes, takes the same lock, restores only
saved config/code, then verifies the old revision's normal poll. It never restores
older DB snapshots over newer delivery receipts. A failed post-switch poll triggers
automatic code/config restoration; its failure result must still be reviewed.
Prepared/backed-up receipts also support interrupted-before-switch or partial-switch
recovery, but accept only their recorded old/new pointers and config hashes.
If restore or service restart fails, inspect the private receipt and live pointers
before retrying. Never rerun an uncertain rollout without checking those first.

All root/systemd and real network stages require Linux validation. Local fake tests
cover switching, validation failures, rollback and retained new receipts. Windows
skips the native POSIX symlink operation; it exercises transaction behavior through
an injected pointer backend. It does not authorize/claim a live deployment.

## Priority history limitation

GitHub exposes IssueFieldAddedEvent, IssueFieldChangedEvent and IssueFieldRemovedEvent
on the Issue timeline. Complete histories can reject late addition, later promotion,
removal and re-addition. Timeline options contain historical names, not option IDs.
Timestamps alone do not distinguish an initial selection from a same-second edit.
The currently observed repository has no independently verified initial-Urgent
creation event. Keep this feature disabled; do not backfill existing tasks.

Official schema: https://docs.github.com/en/graphql/reference/issues#issuefieldaddedevent
