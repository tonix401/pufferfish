"""Command line: serve, manage agents, verify the audit log."""

from __future__ import annotations

import argparse
import os
import sys

from . import audit, auth, db, embed, errors, modules, search, usage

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


def make_ui(args: argparse.Namespace, *, public_url: str):
    """The dashboard config, or None when --ui is off. Secrets come from the environment only."""
    if not args.ui:
        return None
    issuer = args.ui_issuer or args.oidc_issuer
    if not issuer:
        raise SystemExit("--ui needs --ui-issuer (or --oidc-issuer): the dashboard signs in through it")
    admins = [a.strip() for a in [*args.ui_admin, *os.environ.get("PUFFERFISH_UI_ADMINS", "").split(",")] if a.strip()]
    if not admins:
        raise SystemExit("--ui needs at least one --ui-admin or PUFFERFISH_UI_ADMINS (user name, e-mail or subject)")

    from .ui import UiConfig

    session_secret = os.environ.get("PUFFERFISH_UI_SESSION_SECRET")
    if not session_secret:
        print("note: PUFFERFISH_UI_SESSION_SECRET is not set; dashboard sessions end when the server restarts",
              file=sys.stderr)
    cfg = UiConfig(
        issuer=issuer, client_id=args.ui_client_id, admins=tuple(admins),
        client_secret=os.environ.get("PUFFERFISH_UI_CLIENT_SECRET") or None, user_claim=args.ui_user_claim,
        secure_cookies=public_url.startswith("https://"),
    )
    if session_secret:
        cfg.secret = session_secret.encode()
    return cfg


def make_embedder(spec: str | None):
    """The semantic-search embedder named by --embedder / PUFFERFISH_EMBEDDER, or None. Exits with a hint on failure."""
    try:
        return embed.load(spec)
    except Exception as e:  # noqa: BLE001  (missing extra, unknown model, no network)
        raise SystemExit(f"cannot load embedder {spec!r}: {e}") from e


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
    store = db.Store(args.db, make_embedder(args.embedder))
    search.DEFAULTS.update(fusion=args.fusion, alpha=args.alpha, expand=args.expand)
    n = search.sync(store.conn, store.embedder)  # catch up with items written while no index was kept
    if n:
        print(f"indexed {n} items for search", file=sys.stderr)
    try:
        enabled = modules.parse(args.modules)
    except errors.PufferError as e:
        raise SystemExit(f"--modules: {e}") from e
    verifier = make_verifier(args, store, public_url=public_url)
    ui = make_ui(args, public_url=public_url)
    app = server.build_app(store, notes_space=args.notes_space.lstrip("#"), public_url=public_url, allowed_hosts=args.allowed_host, verifier=verifier,
                           issuer_url=args.oidc_issuer, ui=ui,
                           enabled_modules=enabled)
    usage.prune(store.conn)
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


def _client_setup(args: argparse.Namespace) -> int:
    from . import clientsetup

    try:
        print(clientsetup.render(args.client, args.url, args.agent, modules.parse(args.modules), args.notes_space))
    except errors.PufferError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


def _reindex(args: argparse.Namespace) -> int:
    emb = make_embedder(args.embedder)
    conn = db.connect(args.db)
    try:
        n = search.rebuild(conn, emb) if args.full else search.sync(conn, emb)
        print(f"indexed {n} items" + (f" (text and {emb.name} vectors)" if emb else " (text only)"))
    finally:
        conn.close()
    return 0


def _backup(args: argparse.Namespace) -> int:
    from . import backup

    try:
        info = backup.run(args.db, args.to, keep=args.keep)
    except (backup.BackupError, OSError) as e:
        print(f"backup failed: {e}", file=sys.stderr)
        return 1
    print(f"{info['snapshot']} ({info['bytes'] // 1024} KiB, {info['items']} items); files: {info['files_copied']} copied, "
          f"{info['files_present']} already there")
    if info["files_missing"]:
        print(f"WARNING: {len(info['files_missing'])} documents have no file on disk", file=sys.stderr)
        return 1
    return 0


def _agent(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        if args.agent_cmd == "add":
            scopes = [s for s in args.scopes.split(",") if s]
            mods = [m for m in args.modules.split(",") if m] if args.modules else None
            key = auth.create_agent(conn, args.name, scopes=scopes, by="cli", modules=mods)
            shown = f", modules {','.join(m for m in modules.parse(mods) if m != 'core') or 'core only'}" if mods else ""
            print(f"created agent {args.name} ({', '.join(scopes)}{shown}); key (shown once):", file=sys.stderr)
            print(key)
        elif args.agent_cmd == "modules":
            mods = auth.set_agent_modules(conn, args.name, [m for m in args.modules.split(",") if m], by="cli")
            print(f"{args.name}: " + ("all modules the server has" if mods is None else ", ".join(mods) or "core only"))
        elif args.agent_cmd == "revoke":
            auth.revoke_agent(conn, args.name, by="cli")
            print(f"revoked {args.name}")
        elif args.agent_cmd == "list":
            for r in auth.list_agents(conn):
                state = f"revoked {r['revoked_at']}" if r["revoked_at"] else "active"
                print(f"{r['name']:<24} {r['scopes']:<20} {state:<10} modules: {r['modules'] or 'all'}")
    except (auth.AuthError, errors.PufferError) as e:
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


def _runner(args: argparse.Namespace) -> int:
    from . import runner

    return runner.main(args)


def _hook(args: argparse.Namespace) -> int:
    from .runner import hooks

    return hooks.main(args)


def _doc(args: argparse.Namespace) -> int:
    from pathlib import Path

    from . import docclient

    key = os.environ.get("PUFFERFISH_KEY")
    if not key:
        print("error: set PUFFERFISH_KEY to the agent's API key (it is never accepted as an argument)", file=sys.stderr)
        return 2
    if args.doc_cmd == "add":
        missing = [f for f in args.files if not Path(f).is_file()]
        if missing:
            print(f"error: not a file: {', '.join(missing)}", file=sys.stderr)
            return 2
    return docclient.run(args, key)


def _notes(args: argparse.Namespace) -> int:
    import asyncio
    from pathlib import Path

    from . import notesclient

    key = os.environ.get("PUFFERFISH_KEY")
    if not key:
        print("error: set PUFFERFISH_KEY to the agent's API key (it is never accepted as an argument)", file=sys.stderr)
        return 2
    if args.notes_cmd == "import" and not Path(args.dir).is_dir():
        print(f"error: not a folder: {args.dir}", file=sys.stderr)
        return 2
    url = args.url if args.url.rstrip("/").endswith("/mcp") else args.url.rstrip("/") + "/mcp"
    args.url = url
    return asyncio.run(notesclient.run(args, key))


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
    s.add_argument("--ui", action="store_true", help="serve the read-only dashboard at /ui (needs --ui-issuer or --oidc-issuer)")
    s.add_argument("--ui-issuer", help="OIDC issuer for the dashboard login (default: --oidc-issuer). "
                   "Independent of how MCP clients authenticate")
    s.add_argument("--ui-client-id", default="pufferfish-ui", help="OIDC client id of the dashboard")
    s.add_argument("--ui-admin", action="append", default=[],
                   help="user (user claim, e-mail or sub) allowed into the dashboard; repeatable. "
                        "Also read from PUFFERFISH_UI_ADMINS (comma separated)")
    s.add_argument("--ui-user-claim", default="preferred_username", help="claim holding the user name")
    s.add_argument("--notes-space", default=os.environ.get("PUFFERFISH_NOTES_SPACE", "knowledge"),
                   help="note list the note_* tools use when no space is given (env PUFFERFISH_NOTES_SPACE)")
    s.add_argument("--embedder", default=os.environ.get("PUFFERFISH_EMBEDDER"),
                   help="semantic search model, e.g. model2vec:minishlab/potion-base-8M (needs the 'semantic' extra; "
                        "env PUFFERFISH_EMBEDDER). Without it search is text-only")
    s.add_argument("--fusion", choices=search.FUSIONS, default=os.environ.get("PUFFERFISH_FUSION", search.DEFAULTS["fusion"]),
                   help="how hybrid search combines text and semantic ranks (env PUFFERFISH_FUSION)")
    s.add_argument("--alpha", type=float, default=float(os.environ.get("PUFFERFISH_ALPHA", search.DEFAULTS["alpha"])),
                   help="weight of the semantic score with --fusion weighted (0-1)")
    s.add_argument("--expand", type=float, default=float(os.environ.get("PUFFERFISH_EXPAND", search.DEFAULTS["expand"])),
                   help="weight of link-graph expansion of search results (0 = off)")
    s.add_argument("--modules", default=os.environ.get("PUFFERFISH_MODULES", "all"),
                   help="modules to switch on: knowledge,work,automation,admin or all (env PUFFERFISH_MODULES)")
    s.add_argument("--oidc-agent-claim", default="sub", help="claim holding the agent name (default: sub)")
    s.set_defaults(fn=_serve)

    cs = sub.add_parser("client-setup", help="print the config and the instruction block for connecting a client")
    cs.add_argument("client", choices=["claude-code", "hermes", "generic"])
    cs.add_argument("--url", default=os.environ.get("PUFFERFISH_URL", "http://127.0.0.1:8765"), help="server base URL")
    cs.add_argument("--agent", default="my-agent", help="the agent name the key was made for")
    cs.add_argument("--modules", default="all", help="the modules this client will have (shapes the instruction block)")
    cs.add_argument("--notes-space", default="knowledge")
    cs.set_defaults(fn=_client_setup)

    r = sub.add_parser("reindex", help="update the search index (text, links, vectors); --full rebuilds it from scratch")
    r.add_argument("--full", action="store_true")
    r.add_argument("--embedder", default=os.environ.get("PUFFERFISH_EMBEDDER"), help="as for serve")
    r.set_defaults(fn=_reindex)

    b = sub.add_parser("backup", help="snapshot the database and mirror the document files into a folder")
    b.add_argument("--to", required=True, help="backup folder (created if missing)")
    b.add_argument("--keep", type=int, default=14, help="how many database snapshots to keep (default 14)")
    b.set_defaults(fn=_backup)

    a = sub.add_parser("agent", help="manage agents and API keys")
    asub = a.add_subparsers(dest="agent_cmd", required=True)
    add = asub.add_parser("add")
    add.add_argument("name")
    add.add_argument("--scopes", default="read,write", help="comma-separated: read,write,approve,admin")
    add.add_argument("--modules", help="limit the key to some modules, e.g. knowledge (default: all the server has)")
    am = asub.add_parser("modules", help="change which modules a key may use")
    am.add_argument("name")
    am.add_argument("modules", help="comma-separated: knowledge,work,automation,admin; or all")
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

    rn = sub.add_parser("runner", help="serve dashboard-started agent sessions on this device (key from $PUFFERFISH_KEY)")
    rn.add_argument("--config", default="~/.config/pufferfish/runner.json", help="url, device and the profile allowlist")
    rn.add_argument("--once", action="store_true", help="run one session, then exit (for testing)")
    rn.set_defaults(fn=_runner)

    hk = sub.add_parser("hook", help="agent hook: spool this event so the runner shows terminal sessions in the dashboard")
    hk.add_argument("runtime", choices=["claude"])
    hk.set_defaults(fn=_hook)

    d = sub.add_parser("doc", help="store and fetch documents on a pufferfish server (key from $PUFFERFISH_KEY)")
    d.add_argument("--url", default=os.environ.get("PUFFERFISH_URL", "http://127.0.0.1:8765/mcp"),
                   help="server MCP endpoint or root (env PUFFERFISH_URL)")
    d.add_argument("--cafile", help="CA bundle for a self-signed server certificate")
    dsub = d.add_subparsers(dest="doc_cmd", required=True)
    da = dsub.add_parser("add", help="upload files to a document list")
    da.add_argument("files", nargs="+")
    da.add_argument("--space", required=True, help='a document list, e.g. "#uni"')
    da.add_argument("--title", help="title (single file only; default: file name)")
    da.add_argument("--path", help="folder shown in the graph, e.g. uni/ml/lectures")
    da.add_argument("--tags", help="comma-separated")
    da.add_argument("--notes")
    dg = dsub.add_parser("get", help="download the original file of a document")
    dg.add_argument("id", type=int)
    dg.add_argument("-o", "--output", type=__import__("pathlib").Path, help="where to write it (default: its file name)")
    d.set_defaults(fn=_doc)

    nt = sub.add_parser("notes", help="import a folder of Markdown files into a note list, or export one (key from "
                                      "$PUFFERFISH_KEY)")
    nt.add_argument("--url", default=os.environ.get("PUFFERFISH_URL", "http://127.0.0.1:8765/mcp"),
                    help="server MCP endpoint (env PUFFERFISH_URL)")
    nt.add_argument("--cafile", help="CA bundle for a self-signed server certificate")
    nt.add_argument("--space", default=os.environ.get("PUFFERFISH_NOTES_SPACE", "knowledge"), help="note list")
    nsub = nt.add_subparsers(dest="notes_cmd", required=True)
    ni = nsub.add_parser("import", help="create/update notes from DIR/**/*.md (dot folders are skipped)")
    ni.add_argument("dir")
    ni.add_argument("--exclude", action="append", help="glob or folder to skip, e.g. 'skills/' (repeatable)")
    ni.add_argument("--delete", action="store_true", help="also delete notes whose file is gone")
    ni.add_argument("--dry-run", action="store_true", help="only report what would change")
    ne = nsub.add_parser("export", help="write every note to DIR/<path>")
    ne.add_argument("dir")
    nt.set_defaults(fn=_notes)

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
