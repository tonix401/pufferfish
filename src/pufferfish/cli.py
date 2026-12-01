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
    app = server.build_app(db.Store(args.db), public_url=public_url, allowed_hosts=args.allowed_host)
    print(f"pufferfish serving {public_url}/mcp (db: {args.db})", file=sys.stderr)
    uvicorn.run(
        app, host=args.host, port=args.port,
        ssl_certfile=args.tls_cert, ssl_keyfile=args.tls_key, log_level="info",
        # Without a cap, uvicorn waits forever on lingering TLS keep-alive connections.
        timeout_graceful_shutdown=args.shutdown_timeout,
    )
    return 0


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


def _audit(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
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
    s.set_defaults(fn=_serve)

    a = sub.add_parser("agent", help="manage agents and API keys")
    asub = a.add_subparsers(dest="agent_cmd", required=True)
    add = asub.add_parser("add")
    add.add_argument("name")
    add.add_argument("--scopes", default="read,write", help="comma-separated: read,write,admin")
    asub.add_parser("revoke").add_argument("name")
    asub.add_parser("list")
    a.set_defaults(fn=_agent)

    au = sub.add_parser("audit", help="audit log tools")
    ausub = au.add_subparsers(dest="audit_cmd", required=True)
    ausub.add_parser("verify", help="recompute the hash chain")
    au.set_defaults(fn=_audit)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
