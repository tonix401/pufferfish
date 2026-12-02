# Deploying pufferfish

pufferfish is one process with one SQLite file. Back up the file (and its
`-wal`/`-shm` siblings, or use `sqlite3 pufferfish.db ".backup out.db"`). If you store documents, also back up
the `files/` directory next to it (in Docker: the `/data` volume); it holds the originals (see documents.md).
Pick one of the TLS setups below. Plain HTTP is refused on anything but
loopback unless you pass `--insecure`.

## 1. Built-in TLS

```sh
pufferfish --db /var/lib/pufferfish/pufferfish.db serve \
  --host 0.0.0.0 --port 8765 --tls-cert /etc/pufferfish/cert.pem --tls-key /etc/pufferfish/key.pem
```

## 2. Behind a reverse proxy (Caddy example)

Bind pufferfish to loopback and let the proxy terminate TLS:

```sh
pufferfish serve --host 127.0.0.1 --port 8765 \
  --public-url https://hub.example.com --allowed-host hub.example.com
```

```caddyfile
hub.example.com {
    reverse_proxy 127.0.0.1:8765 {
        flush_interval -1          # stream responses (events_wait, SSE)
    }
}
```

`--public-url` sets the URL clients see (used for the OAuth protected-resource
metadata and the default JWT audience). `--allowed-host` adds the proxy's Host
header to the allowlist that guards against DNS rebinding.

## 3. Private network or VPN (Tailscale example)

With Tailscale, `tailscale serve` provides HTTPS with a valid certificate for the
machine's tailnet name. Only tailnet devices can reach it:

```sh
pufferfish serve --host 127.0.0.1 --port 8765 \
  --public-url https://myhost.tailnet-name.ts.net --allowed-host myhost.tailnet-name.ts.net
tailscale serve --bg --https=443 http://127.0.0.1:8765
```

## 4. Docker

```sh
docker build -t pufferfish .
docker run -d --name pufferfish -p 8765:8765 \
  -v pufferfish-data:/data -v /etc/pufferfish:/certs:ro pufferfish
docker exec pufferfish pufferfish agent add alice
```

The default command serves TLS from `/certs/cert.pem` and `/certs/key.pem`.
Behind a proxy on a private Docker network, override it:
`... pufferfish serve --host 0.0.0.0 --insecure --public-url https://hub.example.com`.

## systemd

```ini
# /etc/systemd/system/pufferfish.service
[Unit]
Description=pufferfish MCP coordination server
After=network-online.target

[Service]
User=pufferfish
Environment=PUFFERFISH_DB=/var/lib/pufferfish/pufferfish.db
ExecStart=/opt/pufferfish/.venv/bin/pufferfish serve --host 127.0.0.1 --port 8765 \
    --public-url https://hub.example.com --allowed-host hub.example.com
Restart=on-failure
StateDirectory=pufferfish
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Shutdown waits at most `--shutdown-timeout` seconds (default 5) for open client
connections, so `systemctl stop` doesn't hang.

## Operations

- `pufferfish agent add|list|revoke` manages API keys. Revocation takes effect
  on the next request.
- `pufferfish audit verify` recomputes the hash chain. `audit export > log.jsonl`
  writes it out, and `audit verify --file log.jsonl` checks an export offline.
  Keep exports somewhere the server can't write to, so tampering on the server
  is detectable.
- Admin agents can query the log over MCP with `audit_query`.
