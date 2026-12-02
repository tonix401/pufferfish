# Security

## Reporting

Please report vulnerabilities privately through GitHub security advisories
(Security tab, "Report a vulnerability") rather than in a public issue.

## Model

- **Agent sessions:** with the `automation` module and `--ui`, a dashboard admin can start agents on devices that run
  `pufferfish runner`. The server never executes anything: the runner only offers profiles from its own config file,
  its key can claim only its own device, tool calls need dashboard approval by default and every start, cancel and
  decision is in the audit chain. Session transcripts are truncated, scrubbed of credential-like strings and deleted
  after 30 days. See `docs/sessions.md`.

- **Transport:** TLS (built in or via a proxy). Plaintext is refused on
  non-loopback addresses unless `--insecure` is given. Host headers are checked
  against an allowlist (DNS rebinding protection).
- **Authentication:** per-agent API keys with 256 bits of entropy. Only their
  SHA-256 is stored, and a key is shown once at creation. Optionally, JWTs from
  an OIDC issuer are accepted (signature checked against its JWKS, plus
  iss/aud/exp). Revoked agents are rejected even with a valid JWT.
- **Authorization:** key scopes (`read`, `write`, `admin`), plus per-space roles
  (`owner`, `writer`, `reader`). Private spaces look like missing spaces to
  non-members.
- **Audit:** every change and every denied call is written to an append-only,
  hash-chained log, in the same transaction as the change. Failed logins are
  logged with a key fingerprint, never the key.
- **Integrity:** writes are serialised (`BEGIN IMMEDIATE`). Optimistic
  versions and leases prevent lost updates.

## Limits

- No encryption at rest. Use disk encryption for the database file.
- The audit chain detects tampering. It cannot prevent someone with write
  access to the file from rewriting the whole chain, so keep exports elsewhere.
- No rate limiting. Put a proxy in front if the server is exposed widely.
- Admins can add themselves to private spaces; that is audited, not prevented.
