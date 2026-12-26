# Deployment gates

This repository is not a replacement for an unverified production runtime. Keep
current releases, configuration, credentials, exclusions, activation boundaries
and all delivery receipts intact while preparing integration.

1. Use an existing authorized connection and read the current service, source and
   runtime manifests. Obtain the current runtime files without reading or exporting
   secrets. Import its code and tests after replacing real deployment identifiers
   with explicit private configuration. Keep its repository-scoped comment fix.
2. Compare that runtime with this core. Preserve ordinary notifications, weekly
   summaries, deadline scheduling, directory synchronization and exclusions.
   Synthetic identifiers in this source snapshot are examples, not live targets.
3. Read the actual Project metadata and its unique Priority/Urgent definition.
   Do not add or replace workflow options just to make a test pass.
4. Supply an authenticated creation-time producer that includes the initial
   Priority. Do not instantiate `CreationWitness` from a read-time snapshot,
   unverified external JSON or guessed timestamp equivalence. If such a producer
   is unavailable, keep everyone alerts disabled and report the missing source.
5. Verify the existing bot application/user, guild, general channel and effective
   VIEW_CHANNEL, SEND_MESSAGES, EMBED_LINKS and MENTION_EVERYONE permissions.
   Do not grant additional permissions without the required authorization.
6. Extend only the dedicated alert route in the existing pinned transport.
   A general message, external title, field value or forged payload flag must not
   gain everyone permission. Keep all other routes' mention restrictions.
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
