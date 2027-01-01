# Desktop private access

The desktop client signs in to Core with the existing browser authorization-code
flow and S256 PKCE. OAuth discovery advertises `private_access_version: 1` when
enabled. Pilot mode sets `private_access_required` to false to preserve existing
clients. Install migration `authentication.0017_private_access_lease`
before enabling it.

Set `JMS_PRIVATE_ACCESS_CONFIG` in the Core service environment to the path of a
read-only JSON file readable by the Core service account. Leave the variable
unset for ordinary installations. Explicit `JMS_PRIVATE_ACCESS_MODE=off`
also disables discovery, lease management and private endpoint selection. Use
`pilot` for optional enrollment and `private` only after validating the pilot.
For compatibility, a configured file without a mode uses mandatory private access.
Explicit mode values are trimmed and case-insensitive. An unknown value disables
issuance and returns a configuration error during discovery.
Enforce network isolation at the gateway. OAuth metadata alone does not close
public ports. Service accounts cannot enroll or renew a lease.

The installer pins `JMS_PRIVATE_ACCESS_VIP` to the same address as `service_ip`.
For older overlays without this hint, Core reads the optional configuration only
for private IPv4 host candidates. `JMS_PRIVATE_ACCESS_GATEWAY` names the direct
Web peer (default `jms_web`, or a fixed IPv4 address). Keep Core on the trusted
container network. The gateway must overwrite both Host headers, scheme and
the single forwarded client IP. Only HTTPS to the VIP via that peer with a live
tunnel address selects private ports. A trusted external LB must also replace
client-supplied forwarding headers and exclude the reserved tunnel range.

| JSON property | Purpose |
| --- | --- |
| `group_id` | UUID of the explicitly authorized JumpServer user group |
| `endpoint`, `server_public_key` | Numeric IPv4 UDP endpoint outside the pool (for example `192.0.2.12:443`) and its WireGuard public key |
| `client_network` | Canonical RFC 1918 IPv4 pool, /24 through /30. The network address, broadcast address and service IP are excluded. |
| `service_ip`, `service_url` | Usable address within the pool and its exact `https://<service_ip>` origin on 443. The client receives a single /32 route. |
| `gateway_token` | Independent random credential for the gateway snapshot. Generate at least 32 random bytes and encode as hex. |
| `lease_seconds` | Optional lifetime from 30 to 300 seconds. Defaults to 120 seconds. |

A desktop OAuth token from an authorized account can retrieve the public site
profile with `GET /api/v1/authentication/private-access/lease/`. This does not
allocate an address. The desktop client calls `POST /api/v1/authentication/private-access/lease/` with
its desktop OAuth bearer and `{"public_key":"<device public key>"}`. Repeating
the request renews the lease. The response includes the remaining whole
`ttl_seconds` alongside `expires_at` for compatibility with older clients.
`DELETE` releases the calling session's lease. Before assigning a new address,
Core reclaims leases whose owners are no longer authorized.
Locking the desktop session releases its lease. Normal unlock and re-enrollment
create a new lease identity.

Only the private gateway should be able to reach
`GET /api/v1/authentication/private-access/peers/`. This endpoint requires the
separate gateway bearer and rechecks user, group membership, desktop lock, token
family revocation and expiry on each snapshot. The gateway must remove expired
and revoked peers, including established flows, and expire its last snapshot on
control-plane failure.
