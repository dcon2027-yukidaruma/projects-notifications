# Verified main pull deployment

The public source uses synthetic identifiers. Production source values are
bound from an existing VM-only `~/.config/dcon-projects/bindings.json`, mode 0600
inside a 0700 directory. Its exact schema is `runtime/bindings.schema.json`.
The AST loader substitutes only validated string literals; it verifies immutable
source/runtime manifests before execution and never rewrites release bytes.
Do not copy credentials, member directories, exclusions, databases, or real
deployment bindings to GitHub. Do not run public example configuration live.

The existing service user needs Python 3.11+, OpenSSL, systemd user services and
`gh attestation verify` with the source-ref, source-digest, signer-workflow and
deny-self-hosted-runners flags. Verification uses the downloaded public bundle;
no new GitHub login or inbound runner is required. Preserve the existing service
EnvironmentFile and runtime lock. Bootstrap requires an already authorized VM
session; local CI does not establish VM readiness.

## One-time private bootstrap

1. Confirm the current `dcon-projects.service` owner, actual source/runtime
   manifests, private config, exclusions, directory freshness and existing
   service EnvironmentFile. Resolve any user edits before changing pointers.
2. Copy the reviewed private bindings through the existing approved private
   channel. Validate its actual destination identifiers and certificate pin.
   The bindings file contains no credential, but is private operational data.
   Preserve the existing Google private key and native Priority profile.
3. Download the exact successful main SHA's release ZIP and provenance bundle.
   Verify before executing any code from the archive:

   ```sh
   gh attestation verify projects-notifications.zip --bundle provenance.jsonl \
     --repo OWNER/REPOSITORY \
     --signer-workflow OWNER/REPOSITORY/.github/workflows/ci.yml \
     --source-ref refs/heads/main --source-digest EXACT_MAIN_SHA \
     --deny-self-hosted-runners
   ```

4. Extract the verified release into a private temporary directory. As the
   existing service user, from that directory, perform the first pull:

   ```sh
   umask 077
   /usr/bin/python3 -B -m deploy.agent --repository OWNER/REPOSITORY \
     --activation-profile "$HOME/.config/dcon-projects/urgent-activation.json"
   ```

   The optional activation profile is only for the separately approved first
   Urgent activation. Omit it when preserving an already enabled or disabled
   config. No key, OAuth, share or IAM grant is created. The puller reads main,
   requires successful main-push CI and verifies the attestation against the
   exact source SHA, repository, workflow and hosted runner before extraction.
5. Review the private receipt in `release-operations`, `deployed.json`, service
   state and successful new-revision poll. The first nonposting connection check
   must report exact identities, destination/effective permissions and native
   Priority readiness with zero posts and zero writes. No artificial task or
   test message is required. Existing receipt databases and activation boundaries
   remain in place; old events cannot become new Urgent alerts.
6. Render `projects-release-pull.service.in` with the actual public repository
   name, install it and `projects-release-pull.timer.in` as the existing user's
   `~/.config/systemd/user/projects-release-pull.{service,timer}` (0600), then:

   ```sh
   systemctl --user daemon-reload
   systemctl --user enable --now projects-release-pull.timer
   systemctl --user list-timers projects-release-pull.timer
   ```

## Repeat updates and rollback

The timer checks five minutes after its prior completion. Only
`dcon-projects.service` is restarted. A global release lock and the existing
`run.lock` serialize updates. Each operation verifies current code/config,
retains private backups and uses SQLite backup API under the stopped service.
It changes only code pointers, source revision and its own ExecStart drop-in.
Slack forwarding services, keys, exclusions and data paths are untouched.

Two consecutive complete SHA releases and rollback are exercised with the full
production launcher and real SQLite in hosted Linux integration/E2E tests. These
are fake external-system tests, not evidence of a live VM deployment.

Failed releases are held in `failed-release.json` rather than blindly retried.
Unmanaged config/source changes also hold CD. Ambiguous notification receipts
remain unknown. An operator rollback preserves all later database receipts:

```sh
systemctl --user stop projects-release-pull.timer
# From the reviewed current source, as the existing service owner:
/usr/bin/python3 -B -c 'from pathlib import Path; from deploy.release import Deployment,Host; Deployment(Host()).rollback(Path("REVIEWED_PRIVATE_OPERATION_DIRECTORY"))'
```

Rollback shares the release lock, restores only code/config/drop-in, and marks
`deployed.json` paused. It never restores old database snapshots. Review the
cause and the current release before explicitly resuming CD; never delete
unknown receipts to retry a message. Disable the timer to stop automatic updates.
