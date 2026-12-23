# Protected management contract

The Cloudflare adapter exposes `POST /admin/api/v1` for trusted operator applications. Authentication is required before reading the request body or accessing D1. This is a provider API, not a browser session endpoint: an application server authorizes its human operator and explicit workspace membership before asserting their workspace and actor IDs. Service binding requests require the same credential as HTTP requests. No command accepts a caller-selected provider URL, SQL, bearer route, account token, or arbitrary method.

## Credentials and scope

Install `MANAGEMENT_CREDENTIALS` as a Worker secret using a protected stdin or interactive secret-input workflow. It is a JSON array of credential records with these fields:

| Field | Meaning |
| --- | --- |
| `id` | Stable credential identity using letters, digits, colon, underscore, dot, or hyphen |
| `revision` | Positive safe integer, advanced when replacing its authority |
| `tokenHash` | Lower-case hexadecimal SHA-256 digest of the complete bearer token |
| `expiresAt` | Required. Use a UTC ISO timestamp including milliseconds or JSON `null` for access until revoked |
| `workspaceIds` | Explicit nonempty workspace allowlist |
| `capabilities` | Nonempty subset of `read`, `configure`, `triage`, and `probe` |

Use a timestamp for time-limited access. Set `"expiresAt": null` only for a service that needs ongoing access. Its token remains usable until you remove or rotate the credential, so grant only the required capabilities and workspaces. Omitting the field or using a string such as `"never"` invalidates the catalog. Review deadlines and receipt retention apply to both lifetimes.

Generate a cryptographically random 32-byte base64url value and prefix it with `epm_`. Store the complete token only in the calling server's secret store, never in browser state, source, screenshots, logs, or command arguments. The provider stores its digest, not the token. Credential IDs and digests must be unique; malformed catalogs fail closed. All operations require `read`, with `configure` or `triage` additionally required for the corresponding plan and application, and `probe` required for a manual diagnostic. Status-endpoint and Cloudflare account tokens do not grant management access.

A provider instance owns one target configuration. Allowlisting a workspace intentionally grants it access to that instance's resources; it does not partition targets into separate tenants. Applications own narrower repository or project associations and enforce their own memberships. Use separate provider instances when target configuration itself must be isolated. Operation records are additionally scoped to workspace, actor, credential identity, and credential revision, so one workspace cannot inspect another workspace's receipts even when both can view shared provider resources.

Credential rotation can leave multiple distinct identities in the catalog while operations are reconciled. Do not remove or expire the old identity before recovering its uncertain accepted operations. A replacement revision cannot impersonate the old revision to read receipts. The operator's authenticated D1 recovery path remains available if the old credential is lost; preserve private records and inspect before acting again.

## Request and response

Send `Content-Type: application/json` and `Authorization: Bearer <management-token>`. The versioned envelope is strict, including command-specific input keys:

```json
{
  "version": 1,
  "command": "incidents",
  "input": {
    "workspaceId": "example-workspace",
    "status": "open"
  }
}
```

Successful responses contain `version`, the credential's `capabilities`, and `result`. Errors contain only a fixed `error.code` and `error.message`; callers must not depend on exception text. Responses use `Cache-Control: no-store`. Workspace denial and inaccessible operation identity return `not_found`. Missing or expired credentials return `unauthorized`; insufficient capability returns `forbidden`. Invalid input, stale reviews, storage capacity, and provider unavailability remain distinct. An unavailable response to application is not proof that nothing happened: reconcile the same plan before reviewing another operation.

## Commands

Every command requires `workspaceId`. Optional paging cursors are opaque to callers and bound to the kind and filters of the read. Target pagination also binds the configuration revision; restart pagination after a conflict.

| Command | Additional input | Result |
| --- | --- | --- |
| `snapshot` | None | Configuration metadata, feature readiness, scheduler completion evidence, bounded incident and pending-delivery counts |
| `configuration` | None | Private executing portable document and revision, or an absent configuration |
| `targets` | Optional `cursor` | Target page with response expectations, retained check results, and separate exceptional-state evidence |
| `target` | `targetId` | One target in the same target-page result shape |
| `probe` | `actorId`, `requestId`, `targetId`, `expectedRevision` | One diagnostic of a saved target, separate from scheduled evidence and incidents |
| `incidents` | Optional `status` (`open`, `resolved`, or `all`), `targetId`, `cursor` | Incident page including revisions |
| `incident` | `incidentId`, optional `cursor` | Incident and a page of immutable triage history |
| `configuration_plan` | `actorId`, `expectedRevision`, `configuration` | Review bound to the exact candidate and remote revision |
| `triage_plan` | `actorId`, `expectedRevision`, `incidentId`, `action`, optional `note`, `until` | Review bound to incident state and configuration revision |
| `operation_apply` | `actorId`, `planId` | Stable accepted receipt or a conflict without domain effects |
| `operation_get` | `actorId`, `planId` | Reviewed, expired, or applied operation and retained result |

Configuration plans accept the portable schema documented in the README and enforce the same schedule capacity and canonical size limit as CLI imports. A stale form revision is rejected, not silently rebased over remote edits. Plan creation persists review metadata but does not edit targets. Application commits the configuration, its revision audit, and the accepted operation together. An unchanged candidate still produces an operation receipt but does not rewrite configuration or its audit.

Triage actions are `acknowledged`, `snoozed`, and `dismissed`. Only snooze accepts `until`, which must be a future RFC 3339 timestamp; it is normalized to UTC in the review. Notes are bounded plain text and must not contain secrets. Acknowledgement records attention, not recovery. Snooze delays pending problem delivery but does not pause probes or retract sent messages. Dismissal records an operator resolution; persistent failures can open another incident. The management handler never calls Hookrelay directly. The existing outbox and scheduled delivery own notification attempts and ordering.

The CLI uses the same triage statement builder, and CLI actions invalidate pending management reviews through incident revisions. Incident detail in the CLI shows a bounded latest history and explicitly marks omitted older actions; management history supports paging them.

## Manual diagnostics

The `probe` command requires `read` and the explicit `probe` capability. It checks one saved target using its effective method, timeout, accepted statuses, and response assertions. Callers cannot supply a URL or override the saved checks. A stale configuration revision is rejected before fetching; a configuration change during the request is reported with `configurationMatches: false`. The scheduled enabled setting does not prevent an explicitly authorized diagnostic.

The result contains the caller's correlation `requestId`, target ID, configuration revision and fingerprints, start and completion times, elapsed milliseconds, outcome, HTTP status, and a fixed error code. It contains no response body, response headers, URL, or credential. The request stays within the saved target timeout, including body validation. Request diagnostics log correlation, target ID, revision, outcome, and timings without private endpoint details.

Diagnostics do not update incidents, thresholds, notifications, target state, or the scheduler's retained run evidence. They perform no durable provider writes. A diagnostic pass is separate from scheduled health and does not resolve an incident. The provider does not retain diagnostic receipts or deduplicate `requestId`; trusted calling applications must journal intent and deduplicate before forwarding. A lost response must not be automatically resubmitted. Authority lost after dispatch returns `indeterminate`, which means the request ran but its result cannot be returned under the expired authority. A new deliberate check uses a new request ID.

Deploy the command before granting `probe` to a management credential. Strict clients must support the capability before it is added to their credentials; an older client may reject an unknown capability in all responses. Keep `read` on the credential. Existing read/configure/triage grants do not implicitly authorize diagnostics.

## Freshness and recovery

Read time is not probe time. Each completed scheduled minute can publish one bounded aggregate run-status snapshot. `snapshot.execution` reports the latest recorded run's scheduled, started, and completed times, configured revision, and bounded outcome counts. Its state is `unobserved`, `fresh`, or `stale`. The expected cadence is one minute with two minutes of grace, measured from scheduled time, so a delayed invocation cannot appear fresh merely by finishing late. A run with failed checks can still have fresh completion evidence. Phase and delivery errors remain explicit counts, not successful outcomes. Disabled runs can record completion with no check results when D1 is bound.

`execution.timing` is null before a retained completion; otherwise it contains `schedulerDelayMilliseconds` (started minus scheduled time), `durationMilliseconds` (completed minus started time), and `ageSeconds` (read minus scheduled time, with a minimum of zero). The freshness deadline still uses scheduled time. `execution.lastRun.runId` correlates the snapshot with scheduled-run logs, and `phaseDurationsMilliseconds` records bounded monotonic phase durations. Both fields are optional for legacy snapshots. Phase keys are limited to `configuration`, `reconciliation`, `probing`, `persistence`, `analytics`, `delivery`, `maintenance`, and `run-status`; skipped phases are absent. The snapshot is prepared before its single durable write, so the snapshot omits the run-status phase and its started/completed duration excludes that final write. The correlated completion log includes that write's timing and full monotonic elapsed duration. These diagnostic fields add no per-target healthy writes or history.

Each target's `evidence.check` contains its last retained check, last retained pass, exact freshness deadline, checked configuration revision, configuration match, HTTP status, and fixed error code. Check states are `unobserved`, `passed`, `failed`, `stale`, and `configuration_changed`. Freshness allows the checked interval plus two minutes of grace, measured conservatively from scheduled/check time. Configuration revision and both document and target fingerprints must match; an old A-to-B-to-A result is not proof of the new revision. Any configuration revision change requires new matching checks, even for targets whose own fields were unchanged. The sibling exceptional-state fields and incident ID retain their separate meaning: a passing check can coexist with an open incident awaiting its recovery threshold.

Storage is a ring of 120 minute slots with at most ten results and 16 KiB per slot. First completion wins within the same scheduled minute. Later minutes replace only their older slot; late invocations cannot overwrite a newer slot. Continuous operation covers approximately two hours. Slots are not a complete uptime history or an all-time last-success ledger, and old slots may remain while execution is stopped. A missing retained pass means no matching pass is present in these bounded records, not that a target has never passed. Snapshot failures do not refresh evidence and surface as fixed runtime failures. Reads and HTTP `/healthz` never write a heartbeat or run probes.

The authenticated `endpoint-monitor status` CLI and optional `/api/status` endpoint use the same evidence calculations. Clients must age cached deadlines even when a request fails, the browser is offline, or a historical page is open. Never change a stale state to healthy merely because a read succeeded. Workers Observability remains the diagnostic source for CPU, invocation exceptions, and failures before completion. Missing-run alert delivery requires an independent observer; the stopped scheduler cannot notify about its own absence. These snapshots supply positive evidence and stale detection, not an independent alerting service.

A successful configuration save affects future invocations, not an already-running probe or evidence of endpoint recovery.

Reviews expire after ten minutes. Application rechecks actor, workspace, credential revision and capabilities, expiry, configuration revision, and incident revision where relevant. Acceptance and domain effects use one atomic batch; the acceptance guard also checks database time so a delayed request cannot commit after expiry using an earlier application timestamp. Concurrent duplicate application returns the same receipt and never reapplies the domain operation. Domain failure rolls back acceptance; a lost response can be reconciled with `operation_get`. Accepted receipts retain the original result even if configuration or incident state later changes. They are not a live status view.

Accepted receipts remain available for thirty days. Reviewed raw input is discarded upon acceptance; protected preview metadata, triage notes, and result remain until retention expires. Expired unaccepted reviews and expired receipts are removed when another review is created, not by healthy probes. If a client loses its plan ID, inspect its own operation journal or use protected operator recovery rather than issuing a blind replacement operation.

## Bounded work and plan portability

Management pages contain at most fifty records and explicit continuation cursors. Snapshot counts are bounded samples with a `truncated` flag, not silently incomplete totals. Request bodies are limited to 288 KiB with a five-second total read deadline, including stalled streaming bodies. The executing canonical configuration remains limited to 256 KiB. Credential catalogs are bounded to twenty entries and 16 KiB. Storage permits at most one hundred pending reviews and one thousand retained operation records per provider instance; capacity failures preserve unexpired receipts instead of deleting recovery evidence.

Management reads do not contact targets, query inventory, enqueue notifications, or write probe history. Plans and accepted actions do incur bounded D1 work. These safeguards are application limits, not a measured promise that all management invocations fit the Workers Free CPU allowance. Paid access does not establish Free-plan compliance. Before increasing document size, page size, retention, or operation capacity, measure representative CPU, D1 work, and logging usage and document any Free-plan overage. The management API adds only a fixed failure log event and does not log routine payloads, credentials, target URLs, or notes.
