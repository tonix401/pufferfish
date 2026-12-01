import pytest

from pufferfish import auth, cli, db


def test_agent_add_prints_a_working_key_once(tmp_path, capsys):
    path = tmp_path / "pf.db"

    cli.main(["--db", str(path), "agent", "add", "alice", "--scopes", "read,write"])
    key = capsys.readouterr().out.strip().splitlines()[-1]

    conn = db.connect(path)
    agent = auth.lookup(conn, key)
    conn.close()
    assert agent is not None and agent.name == "alice"


def test_agent_revoke_and_list(tmp_path, capsys):
    path = str(tmp_path / "pf.db")
    cli.main(["--db", path, "agent", "add", "alice"])
    cli.main(["--db", path, "agent", "revoke", "alice"])
    capsys.readouterr()

    cli.main(["--db", path, "agent", "list"])

    out = capsys.readouterr().out
    assert "alice" in out and "revoked" in out


def test_audit_verify_exits_nonzero_on_tampering(tmp_path, capsys):
    path = str(tmp_path / "pf.db")
    cli.main(["--db", path, "agent", "add", "alice"])
    assert cli.main(["--db", path, "audit", "verify"]) == 0

    conn = db.connect(path)
    conn.execute("DROP TRIGGER events_no_update")
    conn.execute("UPDATE events SET agent = 'mallory'")
    conn.close()

    assert cli.main(["--db", path, "audit", "verify"]) == 1
    assert "seq 1" in capsys.readouterr().out


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_bind_without_tls_is_allowed(host):
    cli.check_bind(host, tls=False, insecure=False)


def test_public_bind_without_tls_is_refused():
    with pytest.raises(SystemExit, match="TLS"):
        cli.check_bind("0.0.0.0", tls=False, insecure=False)


def test_public_bind_is_allowed_with_tls_or_explicit_insecure():
    cli.check_bind("0.0.0.0", tls=True, insecure=False)
    cli.check_bind("0.0.0.0", tls=False, insecure=True)


def test_audit_export_and_offline_verify(tmp_path, capsys):
    path = str(tmp_path / "pf.db")
    cli.main(["--db", path, "agent", "add", "alice"])
    cli.main(["--db", path, "agent", "add", "bob"])
    capsys.readouterr()

    assert cli.main(["--db", path, "audit", "export"]) == 0
    dump = tmp_path / "audit.jsonl"
    dump.write_text(capsys.readouterr().out)

    assert cli.main(["--db", path, "audit", "verify", "--file", str(dump)]) == 0
    assert "ok (2 events)" in capsys.readouterr().out

    tampered = dump.read_text().replace('agent:bob', 'agent:eve')
    assert tampered != dump.read_text()
    dump.write_text(tampered)
    assert cli.main(["--db", path, "audit", "verify", "--file", str(dump)]) == 1
    assert "seq 2" in capsys.readouterr().out
