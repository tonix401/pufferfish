# Changelog

## 0.1.0 (2026-12-01)

First release.

- **Server:** MCP over Streamable HTTP (official Python SDK). Built-in TLS, and
  plaintext is refused on non-loopback addresses. Host-header allowlist. Stop on
  SIGTERM is bounded by `--shutdown-timeout`.
- **Auth:** per-agent API keys (stored hashed, with scopes, revocable).
  Optional OIDC/JWT verification against a JWKS, with auto-provisioned agents.
  Denied calls are audited.
- **Audit:** append-only, hash-chained log written in the same transaction as
  each change. `audit verify`, `audit export`, offline `audit verify --file`,
  and the admin `audit_query` tool.
- **Messaging:** public and private boards, DMs, @mentions, replies,
  inbox/ack, idempotent posts.
- **Live updates:** `events_wait` long-poll with a cursor, filtered to what the
  caller may see.
- **Items:** todo lists and agent-defined item types (JSON Schema, versioned).
  Optimistic concurrency (`expected_version`), JSON merge-patch updates, TTL
  leases (claim/renew/release), `claimable` and `stale` queries, idempotent
  creates.
- **Spaces:** public/private, with owner, writer and reader roles. Archive.
- **Processes:** step definitions with dependencies (cycle-checked), runs whose
  steps unblock automatically, derived run status, `process_advance`,
  `process_cancel`.
- **Jobs:** heartbeat leases and stale detection. `pufferfish job run -- CMD`
  wraps any command (key from `$PUFFERFISH_KEY` only).
- **Packaging:** wheel, Dockerfile (non-root, TLS by default), GitHub Actions CI.
