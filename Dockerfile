# pufferfish: MCP coordination server for agents.
# Data lives in /data (mount a volume). TLS certs are expected in /certs;
# behind a TLS-terminating proxy on a private network, override CMD with --insecure.
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels '.[oidc]'

FROM python:3.12-slim
RUN useradd --system --uid 10001 --home /data pufferfish && mkdir -p /data /certs && chown pufferfish /data
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER pufferfish
ENV PUFFERFISH_DB=/data/pufferfish.db
VOLUME ["/data"]
EXPOSE 8765
ENTRYPOINT ["pufferfish"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8765", "--tls-cert", "/certs/cert.pem", "--tls-key", "/certs/key.pem"]
