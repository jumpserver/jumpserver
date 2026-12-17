# Agent MCP authorization and audit

Core provides the authorization and audit boundary for Agent asset operations.
Koko serves MCP Streamable HTTP and executes the asset protocols declared by its
execution adapters. Lina exposes system settings, personal clients and audit
tabs under session and command records. docker-web/Nginx
provides the external entry points, TLS termination and forwarding.

Clients own OAuth discovery, registration, browser login, token storage and
refresh, tool calls and result polling. Codex uses native remote MCP; a separately
developed DSH plugin can use the same contract. Core alone evaluates identity,
organization membership, current asset permissions and required approvals.
Asset credentials and internal execution capabilities are never returned to the
PC client. Koko's `docs/agent-mcp.md` covers deployment forwarding, client setup,
tools, execution semantics and file streaming.

## One-sentence client setup

Personal Settings > Agent / MCP > Connection Guide provides a **Copy for agent**
instruction for the current agent client alongside the manual Codex commands. It
supplies this site's `/core/auth/agent/install.md` guide URL and the exact MCP URL
already available to the signed-in user.

The guide is public, read-only Markdown. It contains generic setup steps, not
instance settings, user/client lists or credentials; request parameters and Host
headers do not populate its content. It adds no OAuth, execution or audit rights.
The common workflow identifies the current client and uses its native remote
MCP configuration and OAuth support. Missing configuration access falls back to
manual setup instructions; unsupported client capabilities are reported without
guessing commands or using asset tools to configure the local client. Automatic
registration requires public-client DCR and HTTP IP-loopback callbacks as
described below. Clients requiring cloud callbacks or CIMD-only registration
cannot use this flow.

Codex and DSH have verified instructions. Codex uses its native MCP management
and OAuth commands. DSH's plugin provides
`jumpserver-mcp setup --url` (or `node` with its installed `lib/cli.js`), reusing
the same state store, client registration and OAuth flow as its existing page.
Neither path replaces conflicting or disabled connections automatically.

An agent needs access to the guide and the current client host's configuration.
The user completes browser login, consent and MFA; remote loopback callbacks may
require forwarding, and a running client/profile may require reloading. Setup
checks connection and tool discovery without operating on assets. The guide is
read only during setup, not injected into every chat, and the ten-tool catalog
and existing permission/audit boundaries remain unchanged. No schema migration
is required.

## Configuration

Deploy the Core feature and apply normal database migrations before enabling
MCP access. The single Agent migration, `terminal.0018_agent_mcp`, creates
execution records, audit evidence and OAuth subject bindings together. Bindings
store the authorizing user and client; authorized organizations are resolved from
current user permissions on each request, without a stored organization scope.

Pre-release test databases that applied an earlier `0018` containing
`terminal_agentoauthbinding.org_id` must synchronize that schema before running
the updated code. Revoke any earlier single-organization authorizations before
dropping the column, requiring fresh consent for all available organizations.
Editing an applied migration does not remove the old column.

The Agent registration has no enable/disable flag or permanent owner field.
For pre-release databases with `terminal_agentapplication.is_active`, explicitly
revoke authorizations and recycle disabled registrations before dropping that
column. Do not turn formerly disabled registrations into usable clients merely
by removing the flag. Retain referenced OAuth identities and audit evidence.

In Lina, open **System Settings > AI Assistant > MCP**. AI Assistant and MCP use
separate permission checks and save requests. Old MCP settings links redirect
to this tab. The MCP page uses
`settings.change_auth` and existing configuration-change auditing. Its API is
`/api/v1/settings/setting/?category=mcp`.

| Core setting | Meaning |
| --- | --- |
| `MCP_ENABLED` | Defaults to `false`; Core rejects token introspection and requests using a context token while disabled, including requests from existing clients. Koko also stops HTTP ingress after synchronizing its component configuration. Accepted operations and audit delivery finish; re-enabling preserves valid client authorizations |
| `MCP_PUBLIC_URL` | The exact external HTTP or HTTPS MCP URL; Core is the sole configuration source. A nonempty value must have a path, with no credentials, trailing slash, query or fragment |
| `MCP_DCR_ENABLED` | Defaults to `false`; allows controlled automatic client registration while MCP access is enabled. The preference can remain saved while MCP is disabled |
| `MCP_DCR_REGISTRATIONS_PER_MINUTE` | Defaults to `30`; deployment-wide limit on anonymous registration attempts per fixed minute window, shared through Redis |
| `SITE_URL` | In **Basic settings > Site URL**, enter the public address users open in their browsers to reach JumpServer. Agent OAuth uses its scheme, hostname and port as the authorization server origin. |

The DCR registration rate is configured through `MCP_DCR_REGISTRATIONS_PER_MINUTE`
in `config.yml` or environment variables and takes effect after Core restarts.
It must be a positive integer; invalid values stop startup. The rate is shared
across all Core workers and users through Redis and is independent of the limit
of ten authorized clients per user. There is no global registration-count quota.

Configuration files and environment variables provide initial values for the page
settings. Page settings override them through Core's normal database settings
mechanism, and Core workers receive updates through the existing settings notification path.
The URL remains editable independently of registration. Enabling MCP requires a
valid nonempty MCP URL and an HTTP or HTTPS Site URL. To clear the MCP URL,
disable MCP access in the same request or beforehand.
Valid UTF-8 percent-encoded paths retain their exact resource identity. Both Core
and Koko reject malformed escapes, decoded trailing slashes, control characters
and backslashes. Koko constructs discovery URLs with URL encoding intact.

Registered Koko components receive `MCP_ENABLED`, `MCP_PUBLIC_URL` and the derived
`MCP_AUTHORIZATION_SERVER` from
`GET /api/v1/terminal/terminals/config/`, using existing component authentication
and `terminal.view_terminalconfig`. These fields are returned independently of the
DCR preference and are not exposed to other component types. The authorization
origin is empty while disabled. Koko reads them at startup
and every 60 seconds, replacing its HTTP configuration without recreating its
execution runtime. Fetch failures, missing fields and invalid values preserve
the last valid configuration; an explicit disable stops new MCP requests.
No initial enabled configuration leaves MCP waiting. Accepted work and
audit storage remain subject to their normal authorization and lifecycle rules.

MCP enablement and addresses remain controlled by Core. Per-node capacities and
queue timeouts are Koko deployment settings; see Koko's MCP documentation for
their defaults and configuration keys. Accepted operations wait for execution
slots, while query, cancellation and disconnect calls have reserved capacity.
Agent OAuth metadata and Koko use the same Site URL origin; the internal
component `CORE_HOST` and incoming Host header do not select that origin.

Deploy a docker-web image that includes the OAuth discovery route
at `/.well-known/oauth-authorization-server`. For a site served by docker-web
at `https://jumpserver.example:8443`, use that address for `SITE_URL`. If the
public MCP path is `/koko/mcp`, set `MCP_PUBLIC_URL` to
`https://jumpserver.example:8443/koko/mcp`. Mount the hostname's full
certificate chain and matching private key in docker-web at
`/etc/nginx/cert/server.crt` and `/etc/nginx/cert/server.key` when using the
default certificate filenames. For a private CA, configure trust on the client
host and in the user's browser.

MCP and file streaming use Koko's ordinary Web terminal `ClientIP()` policy,
without a separate proxy setting. In production, docker-web sanitizes forwarding
headers and backend HTTP ports remain accessible only from trusted internal
networks. Its default `USE_LB=1` overwrites client-supplied `X-Forwarded-For`;
with `USE_LB=0`, the upstream load balancer must sanitize those headers and clients
must not bypass it. Koko reports the resolved IP through component-authenticated
execution requests for the shared connection policy and audit.

Development clients may connect directly to Koko's HTTP port `5000`. Set
`MCP_PUBLIC_URL` to the client-reachable Koko URL ending in `/koko/mcp`, and set
`SITE_URL` to the JumpServer login address reachable by the user's browser.
No forwarding headers means the TCP peer IP is used. Keep direct access within
trusted development networks: the shared policy also parses supplied forwarding
headers. No proxy or development-mode switch is required.

The public URL is also an OAuth resource identifier. Changing it does not rebind
issued credentials or sessions. Finish important sessions, disable MCP, update
the URL and proxy forwarding, then re-enable MCP and confirm Koko's resource
metadata. Clients then update their URL and register/authorize again. New
clients cannot take over another client's sessions. Polling is not an atomic
rollout or a one-minute guarantee during outages.

## Client registration and authorization

The `authorization_servers` field in the MCP resource metadata advertises the
public site origin. Clients request `/.well-known/oauth-authorization-server`
on that origin to discover the authorization and token endpoints. Discovery
responses are not cached.

Core advertises `registration_endpoint` only when MCP and DCR are enabled. Registration
creates a public authorization-code client with no client secret and binds it to
Core's configured MCP resource. The registration body and Host header cannot
select that resource. Registration alone grants no asset access.

The registration profile accepts only literal `127.0.0.1` or `::1` HTTP loopback
callbacks. The registered path and query remain fixed while the local callback
port may vary. The browser redirect permits HTTP only for an active Agent
registration's validated callback; the redirect policies of other OAuth clients
are unchanged. CIMD and dynamic client management are not enabled.

Registration accepts at most 8 KiB of JSON and four callback URIs. Shared limits
default to 30 attempts per minute, configurable through
`MCP_DCR_REGISTRATIONS_PER_MINUTE`. There is no global registration-count quota.
Redis coordination failures reject registration. Clients persist and reuse the
issued client ID.

Each authorization uses:

- `agent:access` scope and the exact MCP `resource` indicator;
- authorization code with PKCE S256;
- browser login and explicit consent covering the user's available organizations;
- public-client token and revocation requests without a client secret.

Consent is required on each authorization, without an organization selector.
Grants cover the signed-in user's currently available organizations,
excluding global/system organizations. Each request rechecks membership and
asset, account and protocol permissions. Core and Koko express this scope with
the signed `all_organizations: true` flag; their identity context has no `org_id`.
The flag grants no administrative authority. Connections resolve the actual
organization from the authorized asset. Clients need not send `X-JMS-ORG`, and a header cannot expand
the grant. Agent access tokens are rejected as ordinary Core API bearer credentials.

The `client_id` is a public registration identifier, never an authentication
credential. After interactive login and consent, the client exchanges the
short-lived authorization code with its PKCE verifier for an access token.
Every MCP request, including file transfers, requires `Authorization: Bearer`
with that token. Koko authenticates to Core as a component for introspection;
Core validates the token's user, scope, exact resource, expiry, revocation and
subject binding before issuing a short-lived component-bound context. Neither
a client ID nor an MCP token authenticates to ordinary Core business APIs.

A registered Agent client can have effective authorization for only one user at
a time. The application stores no permanent user ownership: consent and token
issuance use the existing subject bindings and serialize on the OAuth application
row. A different user must wait until all previous effective authorizations have
been revoked or expired, then complete fresh browser consent and PKCE. Knowing
the public client ID cannot revoke another user's authorization. The original
client can use its old token at the OAuth revocation endpoint before switching
accounts; the same client ID remains reusable. Same-user reauthorization and
refresh remain supported. Ordinary OAuth clients are unaffected by this rule.

External MCP clients continue to connect directly to the configured Koko MCP
address, using an existing registered client ID or DCR when enabled. Their
browser consent, PKCE S256, exact `resource`, token refresh and component
introspection flow is independent of Luna and its local agents. Existing grants
remain subject to the same expiry, revocation and authorization checks. Disabling
DCR still leaves existing registrations usable.

## Revocation and registration maintenance

Disabling DCR stops new registrations and removes registration discovery. It does
not revoke existing grants or stop the MCP service. Clients can revoke tokens
through the advertised OAuth revocation endpoint. In **Personal Settings >
Agent / MCP**, users see their own clients and connection documentation.
Clients use the user's current asset permissions without an organization
binding.
Each user can authorize at most ten distinct clients; reauthorizing the same
client does not consume another slot. Clients with expired
bindings still occupy their personal list slot until revoked or reused by a
new user after the previous authorization has ended.

Each browser authorization has a fixed seven-day deadline. Refresh token
rotation and retries inherit that deadline; access tokens and execution contexts
cannot outlive it. Expiration blocks refresh, bearer access and new operations,
including existing asset sessions, without deleting client registrations or
audit history. Reauthorize from the client to obtain a new seven-day grant;
this does not revive old refresh families or asset sessions. No new setting is
required, and the normal browser login and MFA policy still applies.

New asset sessions inherit their original authorization's deadline rather than
an additional fixed session lifetime. Core imposes no per-user or per-organization
asset-session count quota. Koko reclaims idle connections after 15 minutes without
pending or running work; node capacity, authorization revocation and current asset
permissions continue to control admission and execution. Existing sessions retain
their recorded deadline and can be replaced by creating a new session after upgrade.

The personal API is `/api/v1/authentication/user-agent-clients/`: GET lists the
current user's clients with `expires_at` (the latest usable authorization's
deadline, or latest deadline when expired); POST `{id}/revoke/` revokes that user's authorization in
all organizations. The list reports authorization validity, including usable
refresh tokens, independently of organization membership. It does not return
organization display fields. Execution and audit queries retain their
organization isolation and recheck the user's current permissions.
When no authorization remains, the unused Agent registration
is reclaimed automatically. Referenced OAuth identities and execution history
are retained; an unreferenced identity
can be removed. Revocation records an operation audit with operator, source IP,
client and result. This personal removal reclaims the registration; use the
OAuth token revocation endpoint when retaining the client ID for reuse.
Revocation never deletes another user's authorization or audit history, even if
an older database contains shared registrations. Conflicting effective bindings
from several users fail closed; revoke the old authorizations before reusing
such a client.

Administrators manage system configuration only. User management and settings
do not expose personal client lists or client operations; the former
`agent-clients/` and `agent-client-authorizations/` management APIs are absent.
Koko rechecks idle sessions too, including database connections with open
transactions. Its maintenance loop starts batches at least five seconds apart,
checks up to 16 sessions with one-second request and five-second batch budgets,
and closes connections on explicit authorization denial or missing sessions.
Transient service failures are retried; new dispatch still requires Core.
Batching and network delays mean this is not a five-second node-wide guarantee.

Agent client maintenance runs every ten minutes, with at most ten batches and
a five-second budget checked between batches. Each batch considers up to 500
stale subject bindings and 100 eligible registrations. The run stops when both
backlogs are exhausted or no progress is made. The ordinary daily OAuth token
cleanup is unchanged.
Maintenance preserves unexpired grants, usable access tokens and live refresh
families. While expired bindings remain, the newest one is kept
when a client has no effective authorization, so the personal entry can still
be removed. A new user's consent removes the previous users' inactive bindings
under the same application lock. None of this cleanup deletes execution audits.

It also removes never-authorized dynamic registrations older than seven days,
releasing the registration lock after each batch and recording a summary in task logs.
Related grants, tokens, sessions or audit records prevent deletion; references
are rechecked under the authorization lock order. No manual cleanup API, extra
deployment schedule or management command is needed. Registration coordination
failures leave records for a later attempt.

## Component authorization boundary

The component-operation routes below share the prefix
`/api/v1/terminal/agent/`. They require a registered, active Koko service account
with `authentication.add_superconnectiontoken`, using component authentication
rather than client OAuth bearer authentication. The audit routes described below
use their separate user and auditor permissions.

| Component operation | Contract |
| --- | --- |
| `introspect/` | Validates the external OAuth token, exact resource, all-organization scope and required versioned node capabilities; returns a context bound to these values and the user, client and Koko node for at most five minutes |
| `assets/` | Searches current authorized assets, accounts and supported protocols using that context |
| `sessions/` | Creates an idempotent logical asset session and connection action; applies existing connection controls |
| `sessions/list/`, `sessions/get/` | Lists active sessions or recovers bounded public metadata by ID/original connection key; never returns credentials or restores a transport |
| `sessions/<id>/credentials/` | Releases connection credentials to the bound Koko node once, after authorization |
| `sessions/<id>/check/`, `bind/`, `close/` | Revalidates authority, binds the real terminal session, or closes the logical session after dispatched work drains |
| `actions/` | Registers an immutable operation and its request hash |
| `actions/list/`, `actions/lookup/` | Lists current/recent actions for a required session ID, or finds an action by its original key, within the operational result window |
| `actions/<id>/authorize/`, `claim/` | Rechecks current authority and approvals, then grants dispatch once |
| `actions/<id>/get/`, `cancel/` | Queries or cancels actions belonging to the authenticated user, client and organization |
| `actions/<id>/events/` | Accepts ordered execution evidence from the bound node |

Session capabilities bind the node and durable session; they never carry asset
credentials. Each new operation rechecks the grant, user, organization,
connection controls and asset permissions. Normal token rotation preserves the
grant family. Revocation, removal of the user or permissions, or a removed
registration prevents further dispatch. Without a refresh family, the original
access token must remain unexpired.

Asset discovery supports `asset_id` within the authorized asset set and optional
`account_offset` (0–100,000). Each asset returns at most 100 accounts with
`accounts_next_offset`; real account rows are paged before permission expansion.

Recovery lists use bounded offset pages of at most 100 rows and an optional
`status` filter. `actions/list/` requires `session_id` and lists only that
session's current/recent actions. `sessions/get/` accepts exactly one of
`session_id` or the original connection `idempotency_key`. `actions/lookup/`
requires the original operation `idempotency_key`; its `session_id` filter is
optional. Known action IDs use `actions/<id>/get/`. Ambiguous keys across
organizations require an ID (or an action's `session_id` filter). Queries cannot
select another user, client, node or arbitrary organization. Current session
capability hints contain permitted action effects, execution mode and whether
command context needs review; dispatch still rechecks authority and approvals.
Expired sessions remain historical records and cannot restore a native connection.

Component validation errors include a stable `code` with their existing detail.
Koko translates recognized public codes without exposing arbitrary Core error
bodies or credential details. This error presentation is confined to Agent
component endpoints; ordinary Core APIs retain their existing contract.

### MCP tool boundary

Koko exposes ten MCP tools. Core component routes and action kinds express
stable authorization effects rather than duplicating the public tool catalog:

| Koko MCP tool | Core route or action |
| --- | --- |
| `search_assets` | `assets/` |
| `connect_asset` | `sessions/` |
| `query_sessions` | `operation=get/list` uses `sessions/get/` or `sessions/list/` |
| `disconnect_asset` | `sessions/<id>/close/` |
| `execute_command` | Action kind `execute_command` |
| `query_actions` | `operation=get` uses action get or lookup; `operation=list` uses `actions/list/` |
| `cancel_action` | `actions/<id>/cancel/` |
| `file_read` | `operation=list/stat/read/download` maps to `file_list/file_stat/file_read/file_download` |
| `file_write` | `operation=write/upload/mkdir/rename/remove` maps to `file_write/file_upload/file_mkdir/file_rename/file_remove` |
| `open_terminal` | Action kind `open_terminal` |

Each file action retains its own connect, download, upload or delete permission
and audit kind. Component introspection accepts the resource, token and node
capability declaration; client-selected organization fields are rejected.

### Execution capabilities and extension

Koko supplies `capabilities` during component-authenticated introspection:
version `1` and a `protocols` mapping from adapter names to `shell`, `process`,
`pipeline`, `database` or `files`. Declarations allow 1–32 protocol names of at
most 16 characters; unknown versions, modes and malformed names are rejected.
MCP clients cannot supply this declaration. Core signs it into the node-bound
context and returns only protocols in both the declaration and current
asset/account permissions.

Session creation applies the same intersection and stores the derived execution
mode in the existing request JSON. Refreshing capabilities cannot reinterpret
an existing session or reuse its idempotency key with another mode. Capability
declarations and stored execution modes are required; missing or unsupported
values are rejected. Core contains no protocol-driver fallback list.

The bound execution mode also determines successful command evidence. `shell`
and `process` require an integer zero process exit code; Koko uses `process` for
bounded Kubernetes queries. `pipeline` requires an explicit
`pipeline_state=Completed`, `had_errors=false`, and either no process exit code
or an integer zero exit code. Pipeline fields cannot replace process-exit proof
for shell or process sessions. Working directory and environment fields remain
SSH-only. File and database execution policies remain separate.

Koko owns tool names, tool-specific schemas and execution adapters. Core owns
stable action policies: permitted execution modes, authorization-relevant
fields, connect/upload/download/delete permissions, approvals, request binding
and audit. A new driver for an already supported asset protocol or a new tool
using an existing action needs no Core adapter-list change. A new security
effect requires an explicit Core policy; node declarations cannot invent
permissions or bypass connection controls. Unknown actions remain rejected.

## Approval and human interaction

Session and action idempotency keys are unique per organization, user and client.
Reusing a key with different parameters is rejected. Core claims an action
atomically once. Command approval tickets contain the immutable request and its
SHA256 and bind the original action, terminal session and current ACL. Changes
to the ticket or policy invalidate an outstanding approval. SSH commands have a
4,096-character limit; working directory and environment are explicit fields.
Agents do not send raw interactive terminal input through these APIs.

When command filters apply, a nonempty working directory or environment cannot
be authorized from the command text alone. Such a request must match a review
rule and pass the existing full-request approval. Automatic accept, warning and
unmatched paths reject contextual requests with a controlled-terminal handoff
hint. This is checked again at dispatch claim, including previously queued work.
Context-free commands retain normal command filtering; sessions without command
filters still support explicit context. Rejected actions and their original
requests remain auditable.

The `warning` command policy permits execution while retaining the matched rule
and risk in the action audit and using the existing warning notification flow.
The `notify_and_warn` policy requires interactive confirmation: native execution
is rejected with instructions to use `open_terminal`, whose existing terminal
flow collects that confirmation. Cancelling or terminating a pending action also
closes its pending approval. Shared connection review tickets remain open while
another connection still needs them.

Only the logged-in owner can use `authorization_url` at
`/core/auth/agent/session/<id>/` to supply credentials, a reason or MFA.
The first connection check can create the review ticket asynchronously.
While review is pending, session and connection action queries return the
same `ticket_url` for every approval level. Each reviewer opens the ticket
when their task becomes active. Command reviews use `approval_url`.
Credentials stay in Core. MCP connections,
including Agent terminal handoff, reject face verification and online face
monitoring with `mcp_face_not_supported`; use the ordinary Web Terminal instead.

`open_terminal` creates an `awaiting_input` action and a human handoff URL. The
owner starts a separate, one-time connection through the existing Luna/Koko
terminal flow. Only creation of the actual terminal session completes the
handoff; subsequent input uses existing ACL filtering, audit and recording. It
shares no Shell context with independent Agent commands.

Handoff remains available after automatic connection failure while the logical
session and grant are valid. It rechecks current asset/account/protocol
permission and uses a fresh token with normal connection ACLs. Closed, expired
or revoked sessions cannot be reopened. Both Agent handoff and the web API use
`ConnectionTokenService` for token creation and ACL initialization.

The authorization page advances pending approval and account preparation while
refreshing, reports completion and connection failures, and hides controls after
the connection is cancelled, rejected or expired.

## Audit, limits and recovery

Terminal source `AG` identifies automatic Agent execution. `AH` identifies an
Agent-initiated human terminal: its actual terminal and file-panel SFTP connections
appear with ordinary user sessions, labeled "Agent initiated". The initiating
`open_terminal` action remains in Agent audit. Its SFTP side connection does not
complete the handoff or replace the interactive terminal reference.
Before updating the pre-release test environment, obsolete completed Agent audit
records can be removed while retaining active sessions. If retaining older human
terminals, reclassify `AG` to `AH` using exact `AgentAction.interactive_session`
references; do not infer origins from usernames, asset names or timestamps.

File Transfer keeps the existing all-records view and adds an Agent transfer tab.
The existing FTP audit API accepts `category=agent`, `user` or `unknown`; category
filtering precedes pagination and export. Sources are read from the existing
terminal session in one indexed batch per displayed/exported page, matching both
session ID and organization. Missing or malformed references remain unknown.
No FTP log fields or indexes are added; after the source session is removed, its
file logs may remain but their source becomes unknown. Large-history filtering
still needs deployment-specific query-plan checks because FTP logs lack a session
index. Agent session details reuse `?session=<terminal-session-id>` to show FTP
audit and retained downloads, independently requiring `audits.view_ftplog`.

Lina provides Agent sessions under Session Records and Agent actions under
Command Records. JSON routes remain under `/api/v1/terminal/agent/audit/`.
Session and action evidence require `terminal.view_agentsession` and
`terminal.view_agentaction` independently, within the reader's audit organization
scope. Ownership and OAuth authorization do not grant historical audit browsing.
Session metadata does not embed action requests or output. Action details include
their own asset/account/client and terminal session references without requiring
session audit permission. Terminal replay and retained file downloads retain
their separate permissions. Evidence-detail reads generate operation logs.
Audit lists use bounded 100-row offset pages; event pages use immutable sequence
cursors. Lina navigation carries `oid`, which selects an organization without
granting access. The standalone Core audit pages and MCP `audit_url` are removed;
Core keeps owner-only approval, credential and terminal handoff controls for
valid sessions.

Operational queries remain available without audit permissions. They validate
the current OAuth user, client, node, resource and organization and the original
session grant. Session lists contain only unclosed, unexpired sessions. Action
lists require `session_id` and contain active work in a valid session and final
results completed less than 15 minutes ago. Known action IDs, original keys,
cancellation responses and idempotent replay responses follow the same result
window. `result_expires_at` is fixed at server `date_finished` plus 15 minutes;
polling, pagination, OAuth refresh and late evidence cannot extend it. Closed or
expired session metadata can be confirmed for 15 minutes after the earlier of
closure and expiry. Expired pickup returns HTTP 410 with `result_expired`:
clients must stop, not refresh OAuth or resubmit the operation. File byte pickup
and Koko's local journal obey the same Core authorization. Evidence delivery,
audit access and retention are independent of this operational window.

Each event has a UUID and a strictly increasing per-action sequence. Exact
retries are acknowledged; changed evidence, gaps and active-state regressions
are rejected. Late observations remain in the record without replacing a
terminal status or result. The bound component can deliver late evidence after
OAuth expiry/revocation or session closure. Koko retains its encrypted outbox
until Core acknowledges delivery.
Koko also budgets encoded evidence before persistence and reserves space for the
terminal event. Delivery rotates between actions while preserving each action's
event order; one persistently rejected action cannot block unrelated evidence.

Closing a session cancels unclaimed and pending human operations and refuses
closure while dispatched operations are running. Cancellation of running work
requires confirmed remote termination; otherwise the result remains uncertain.
When recovery cannot establish whether Core received a claim, an `unknown`
receipt can also terminate an unclaimed action. Repeating that receipt is
idempotent and prevents later dispatch of the action.
Native session closure uses the existing terminal-session update flow, including
configured end-of-session credential rotation. Repeated closure does not repeat
that transition.

Limits include 32 pending actions per session, 64 KiB requests (512 KiB encoded JSON for
`file_write`, whose UTF-8 content is separately limited to 64 KiB), 128 KiB events
and 16 MiB evidence per action, with space reserved for final evidence. Command
approval validity is 15 minutes.
The single-node release does not fail over uncertain actions to another worker.

The existing daily audit cleanup applies `TERMINAL_SESSION_KEEP_DURATION` to
Agent audit records too. Sessions closed before the retention cutoff, or expired
before it without a close receipt, are removed in bounded batches together with
their actions and events. Live native/interactive connections and recent action
activity or evidence defer deletion. Removing a Koko component retains its node
identity and Agent audit history while deleting its service account.
Encrypted backups must cover the Agent audit tables.
Connection credential records use the existing token retention task. Active
Agent connections are excluded from early cleanup until their bounded session
expires or closes; audit records retain the immutable requested
asset/account/protocol after the credential record is removed.

## Validation

Run the relevant tests with an isolated PostgreSQL database and Redis and bounded
parallelism:

```sh
python apps/manage.py test terminal.test_agent terminal.test_agent_oauth \
  authentication.tests.test_agent_registration settings.test_mcp_settings \
  --parallel 1
python apps/manage.py check
python apps/manage.py makemigrations --check --dry-run
```

These checks cover Core's execution, organization-bound OAuth, registration and
settings contracts. Deployment acceptance separately exercises browser login,
multi-organization authorization, asset authorization, approvals, handoff, audit
access and reverse-proxy behavior against isolated assets.
