"""Command line: serve, manage agents, verify the audit log."""

from __future__ import annotations

import argparse
import os
import sys

from . import audit, auth, db

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
DEFAULT_DB = os.environ.get("PUFFERFISH_DB", "pufferfish.db")


def check_bind(host: str, *, tls: bool, insecure: bool) -> None:
    """Refuse to expose plaintext HTTP beyond loopback unless explicitly asked to."""
    if host not in LOOPBACK and not tls and not insecure:
        raise SystemExit(
            f"refusing to bind {host} without TLS: pass --tls-cert/--tls-key, "
            "put a TLS reverse proxy in front and bind 127.0.0.1, or pass --insecure"
        )


def make_verifier(args: argparse.Namespace, store: db.Store, *, public_url: str):
    """API keys always work; with --oidc-issuer, JWTs from that issuer work too."""
    keys = auth.ApiKeyVerifier(store)
    if not args.oidc_issuer:
        return keys
    from . import oidc

    jwt = oidc.JwtVerifier(store, issuer=args.oidc_issuer, audience=args.oidc_audience or public_url + "/mcp",
                           jwks_url=args.oidc_jwks_url, agent_claim=args.oidc_agent_claim)
    return oidc.ChainVerifier(keys, jwt)


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from . import server

    tls = bool(args.tls_cert and args.tls_key)
    if bool(args.tls_cert) != bool(args.tls_key):
        raise SystemExit("--tls-cert and --tls-key go together")
    check_bind(args.host, tls=tls, insecure=args.insecure)
    scheme = "https" if tls else "http"
    host = f"[{args.host}]" if ":" in args.host else args.host
    public_url = args.public_url or f"{scheme}://{host}:{args.port}"
    store = db.Store(args.db)
    verifier = make_verifier(args, store, public_url=public_url)
    app = server.build_app(store, public_url=public_url, allowed_hosts=args.allowed_host, verifier=verifier)
    print(f"pufferfish serving {public_url}/mcp (db: {args.db})", file=sys.stderr)
    try:
        _run_uvicorn(uvicorn, app, args)
    finally:
        store.close()
    return 0


def _run_uvicorn(uvicorn, app, args: argparse.Namespace) -> None:
    uvicorn.run(
        app, host=args.host, port=args.port,
        ssl_certfile=args.tls_cert, ssl_keyfile=args.tls_key, log_level="info",
        # Without a cap, uvicorn waits forever on lingering TLS keep-alive connections.
        timeout_graceful_shutdown=args.shutdown_timeout,
    )


def _agent(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        if args.agent_cmd == "add":
            scopes = [s for s in args.scopes.split(",") if s]
            key = auth.create_agent(conn, args.name, scopes=scopes, by="cli")
            print(f"created agent {args.name} ({', '.join(scopes)}); key (shown once):", file=sys.stderr)
            print(key)
        elif args.agent_cmd == "revoke":
            auth.revoke_agent(conn, args.name, by="cli")
            print(f"revoked {args.name}")
        elif args.agent_cmd == "list":
            for r in auth.list_agents(conn):
                state = f"revoked {r['revoked_at']}" if r["revoked_at"] else "active"
                print(f"{r['name']:<24} {r['scopes']:<20} {state}")
    except auth.AuthError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    return 0


def _job(args: argparse.Namespace) -> int:
    import asyncio

    from . import jobclient

    key = os.environ.get("PUFFERFISH_KEY")
    if not key:
        print("error: set PUFFERFISH_KEY to the agent's API key (it is never accepted as an argument)",
              file=sys.stderr)
        return 2
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        print("error: no command given (pufferfish job run ... -- COMMAND ARGS)", file=sys.stderr)
        return 2
    return asyncio.run(jobclient.run(args.url, key, args.space, args.name, cmd, ttl=args.ttl, cafile=args.cafile))


def _audit(args: argparse.Namespace) -> int:
    import json

    if args.audit_cmd == "verify" and args.file:
        with open(args.file) as f:
            rows = [json.loads(line) for line in f if line.strip()]
        ok, bad = audit.verify_rows(rows)
        n = len(rows)
    else:
        conn = db.connect(args.db)
        try:
            if args.audit_cmd == "export":
                for line in audit.export(conn):
                    print(line)
                return 0
            ok, bad = audit.verify(conn)
            n = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        finally:
            conn.close()
    if ok:
        print(f"audit chain ok ({n} events)")
        return 0
    print(f"audit chain BROKEN at seq {bad} ({n} events)")
    return 1


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pufferfish", description=__doc__)
    p.add_argument("--db", default=DEFAULT_DB, help="SQLite database path (env PUFFERFISH_DB)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the MCP server (Streamable HTTP)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--tls-cert")
    s.add_argument("--tls-key")
    s.add_argument("--insecure", action="store_true", help="allow plaintext HTTP on a non-loopback address")
    s.add_argument("--public-url", help="external base URL when behind a reverse proxy")
    s.add_argument("--allowed-host", action="append", help="extra allowed Host header (repeatable)")
    s.add_argument("--shutdown-timeout", type=float, default=5.0,
                   help="seconds to wait for open client connections on shutdown")
    s.add_argument("--oidc-issuer", help="also accept JWTs from this OIDC issuer (needs the 'oidc' extra)")
    s.add_argument("--oidc-audience", help="expected aud claim (default: <public url>/mcp)")
    s.add_argument("--oidc-jwks-url", help="JWKS URL (default: from the issuer's discovery document)")
    s.add_argument("--oidc-agent-claim", default="sub", help="claim holding the agent name (default: sub)")
    s.set_defaults(fn=_serve)

    a = sub.add_parser("agent", help="manage agents and API keys")
    asub = a.add_subparsers(dest="agent_cmd", required=True)
    add = asub.add_parser("add")
    add.add_argument("name")
    add.add_argument("--scopes", default="read,write", help="comma-separated: read,write,admin")
    asub.add_parser("revoke").add_argument("name")
    asub.add_parser("list")
    a.set_defaults(fn=_agent)

    j = sub.add_parser("job", help="report commands as jobs to a pufferfish server")
    jsub = j.add_subparsers(dest="job_cmd", required=True)
    jr = jsub.add_parser("run", help="run COMMAND and report it as a job (key from $PUFFERFISH_KEY)")
    jr.add_argument("--url", default=os.environ.get("PUFFERFISH_URL", "http://127.0.0.1:8765/mcp"),
                    help="server MCP endpoint (env PUFFERFISH_URL)")
    jr.add_argument("--space", required=True, help='a list with item_type "job", e.g. "#jobs"')
    jr.add_argument("--name", required=True, help="job name")
    jr.add_argument("--ttl", type=int, default=120, help="heartbeat window in seconds (10-86400)")
    jr.add_argument("--cafile", help="CA bundle for a self-signed server certificate")
    jr.add_argument("cmd", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    j.set_defaults(fn=_job)

    au = sub.add_parser("audit", help="audit log tools")
    ausub = au.add_subparsers(dest="audit_cmd", required=True)
    v = ausub.add_parser("verify", help="recompute the hash chain (of the DB, or of an export with --file)")
    v.add_argument("--file", help="verify a JSONL export instead of the database")
    ausub.add_parser("export", help="write the audit log as JSON lines to stdout")
    au.set_defaults(fn=_audit)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
