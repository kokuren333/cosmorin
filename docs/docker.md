# Running Cosmorin with Docker

Use Docker Engine with Compose v2 or Docker Desktop. Run the commands from the
root of the public snapshot.

On Ubuntu, install `docker.io` together with `docker-compose-v2` to enable
`docker compose`:

```sh
sudo apt update
sudo apt install docker.io docker-compose-v2
docker compose version
```

## First start

```sh
(umask 077; cp -n config/orch.toml config/local.toml)
openssl rand -hex 32
export COSMORIN_UID="$(id -u)" COSMORIN_GID="$(id -g)"
```

Put the generated value in `[auth].token` in `config/local.toml`. The Compose
build uses your non-root UID and GID so the app can write to the configuration
directory and its data volume. Keep those IDs the same for an existing volume.
It also needs read access to the login files you choose to mount.

```sh
docker compose up --build -d
docker compose exec cosmorin orch doctor
```

Open `http://127.0.0.1:8000/` and sign in with your token. The published port is
on the host loopback. To change it, set `COSMORIN_PORT` before running Compose.
Compose sets the internal listener and port for the public profile.

Chat history and artifacts live in the `cosmorin-data` named volume.
`docker compose down` keeps that volume. Brain settings are saved in the
mounted `config/local.toml` file.

## Use your CLI login

The Dockerfile installs Claude Code 2.1.332, Codex 0.172.0, and Google's
official Antigravity CLI 1.5.25 for Linux x86-64 and ARM64. The image is built
without any user login state. Sign in to the official CLI on the host using
your own account. Start Compose with the overlay for the CLI you use.

```sh
docker compose -f docker-compose.yml -f docker-compose.claude.yml up --build -d
docker compose -f docker-compose.yml -f docker-compose.codex.yml up --build -d
docker compose -f docker-compose.yml -f docker-compose.agy.yml up --build -d
```

The lines above are alternatives. To use several CLIs together, pass their
overlays as additional `-f` arguments in a single command. Use the same set of
overlays for subsequent commands.

| Overlay | Read-only files from the host | Override variables for the host directories |
|---|---|---|
| Claude Code | `.credentials.json` in the Claude config directory | `COSMORIN_CLAUDE_DIR` (defaults to `~/.claude`) |
| Codex | `auth.json` in the Codex config directory | `COSMORIN_CODEX_DIR` (defaults to `~/.codex`) |
| Antigravity | `antigravity-oauth-token` from the CLI config directory and `credential-user-scope` from the scope directory | `COSMORIN_AGY_DIR` (defaults to `~/.gemini/antigravity-cli`) and `COSMORIN_AGY_SCOPE_DIR` (defaults to `~/.config/antigravity`) |

The overlays require file-based login state. If your host login is stored
only in an OS keychain, use the vendor's supported file-based login on a
trusted host where available, or choose another brain. Keep all existing
permissions. CLI settings, hooks, and history stay on the host. The CLI
can write scratch data, locks and caches to its own container home.

In **Settings → Brains**, test the selected preset. Executable detection
can show a preset even when its login is missing. When login expires, stop
the service, sign in again on the host, and recreate the container. For
example, with the Antigravity overlay:

```sh
docker compose -f docker-compose.yml -f docker-compose.agy.yml stop
agy
docker compose -f docker-compose.yml -f docker-compose.agy.yml up --force-recreate -d
```

The fresh container mounts the current files even if the CLI replaced them
during login. The named Cosmorin data volume is kept. For the trust model,
see [SECURITY.md](../SECURITY.md).

## Use a local model running on the host

Set the built-in local brain in `config/local.toml` to the host’s
OpenAI-compatible endpoint and model ID.

```toml
[server]
strata_url = "http://host.docker.internal:8080/v1"
strata_model = "local"
```

On Linux Docker Engine, add the host gateway mapping when starting the app.

```sh
docker compose -f docker-compose.yml -f docker-compose.local-llm.yml up --build -d
```

The model server must listen on an address reachable from the Docker bridge.
On Linux, a service listening only on the host’s loopback needs a listener or
relay on the bridge-facing interface. Docker Desktop provides the
`host.docker.internal` hostname. Run `orch doctor` in the container to check
that the model list is reachable, then select the local brain for chat. The
[engine power commands](brains.md#8-ローカルエンジンの電源操作) run inside the
container. The native systemd examples assume Cosmorin and the model server
are installed on the same host.

## Open the app from your phone

On the host, run `tailscale serve --bg 8000` using the published port you chose.
Open the HTTPS URL it reports from your phone on the same tailnet, and sign in
with the Cosmorin token.

The bundled article workflow uses bubblewrap for offline helpers. Check the
L1 result in `orch doctor` to see whether your Docker environment permits the
required namespaces. On the Linux Docker configuration exercised for this
snapshot, doctor reports `E_CAP_L1_PROBE_FAILED` and program-backed workflows
stop before execution.
