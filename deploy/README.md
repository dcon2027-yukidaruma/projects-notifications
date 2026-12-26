# Deployment gates

This repository is not a replacement for an unverified production runtime. Keep
current releases, configuration, credentials, exclusions, activation boundaries
and all delivery receipts intact while preparing integration.

1. Use an existing authorized connection and verify the current service, source
   and runtime manifests against the private release plan. The current runtime
   code and tests have been imported here with synthetic identifiers. Deployment
   must use a separately verified private candidate with the actual mapping;
   these example pins must never replace production pins or configuration.
2. Compare that runtime with this core. Preserve ordinary notifications, weekly
   summaries, deadline scheduling, directory synchronization and exclusions.
   Synthetic identifiers in this source snapshot are examples, not live targets.
3. Read the actual Project metadata and its unique Priority/Urgent definition.
   Do not add or replace workflow options just to make a test pass.
4. Use `mode: new_task_event`. The ordinary Journal's added event and same-snapshot
   native Priority decision are saved atomically. This captures the value when
   the first ordinary notification is generated. Later edits never requalify it.
   The legacy injected `CreationWitness` path is not required by this mode.
5. Verify the existing bot application/user, guild, general channel and effective
   VIEW_CHANNEL, SEND_MESSAGES, EMBED_LINKS and MENTION_EVERYONE permissions.
   Do not grant additional permissions without the required authorization.
6. Retain the dedicated alert route in the integrated pinned transport.
   A general message, external title, field value or forged payload flag must not
   gain everyone permission. Keep all other routes' mention restrictions.
   Default config stays disabled. Explicit `--enable-urgent` uses the reviewed
   private profile only after native-definition and effective-rights verification.
7. Run source/runtime/weekly/urgent regression tests through the actual launcher
   and run its live connection check with POST disabled. Test unknown receipts,
   concurrent workers, re-additions, initialization and priority edits offline.
8. During an approved rollout, stop only the affected service, acquire its existing
   run lock, take private SQLite/config backups, validate immutable candidate
   manifests and switch atomically. Preserve all old rows and cursors. Record the
   new urgent baseline before permitting new future creation events.
9. Verify the new process's normal scheduled poll, directory freshness, exclusions,
   other notification paths and zero historical alerts. Do not create fake tasks
   or send a trial everyone mention to a real channel.

If a POST's outcome is unknown, reconcile with Discord before any operator retry.
Do not delete its receipt row or restore an older database over newer receipts.
Keep actual configuration, hostnames, private URLs, IDs, member mappings and logs
outside this repository and its history. Public visibility requires a separate
complete review; a private repository is not permission to upload credentials.
