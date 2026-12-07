# SPDX-License-Identifier: Apache-2.0
FROM node:24-trixie-slim

ARG APP_UID=1000
ARG APP_GID=1000

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates python3 python3-yaml \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global --no-audit --no-fund \
        @anthropic-ai/claude-code@2.1.332 @openai/codex@0.172.0 \
    && npm cache clean --force

COPY docker/install-agy.py /tmp/install-agy.py
RUN python3 -I /tmp/install-agy.py && rm /tmp/install-agy.py

ENV HOME=/var/lib/cosmorin-cli \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/cosmorin
COPY . .
ENV PYTHONPATH=/opt/cosmorin/third_party/wasm/host
RUN python3 -I scripts/fetch_wasi_runtime.py --install-wasmtime "$PYTHONPATH" \
    && python3 -c 'import wasmtime' \
    && python3 -I scripts/fetch_wasi_runtime.py \
    && python3 -I scripts/fetch_wasi_runtime.py --verify
# The snapshot is generated with a private umask. Let the runtime user traverse the copied tree.
RUN test "$APP_UID" -gt 0 && test "$APP_GID" -gt 0 \
    && find . -type d -exec chmod 0755 {} + \
    && (getent group "$APP_GID" >/dev/null || groupadd --gid "$APP_GID" cosmorin) \
    && usermod --uid "$APP_UID" --gid "$APP_GID" --home "$HOME" node \
    && install -d -m 0700 -o "$APP_UID" -g "$APP_GID" \
        "$HOME" "$HOME/.claude" "$HOME/.codex" "$HOME/.config" "$HOME/.config/antigravity" \
        "$HOME/.gemini" "$HOME/.gemini/antigravity-cli" /opt/cosmorin/data \
    && ln -s /opt/cosmorin/docker/orch-command /usr/local/bin/orch \
    && ln -s /opt/cosmorin/docker/orch-command /usr/local/bin/orchd

USER node
EXPOSE 8000
ENTRYPOINT []
CMD ["/usr/local/bin/orchd"]
