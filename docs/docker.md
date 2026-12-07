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
directory and the CLI directories you choose to share. Keep those IDs the same
for an existing data volume.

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

The image contains Claude Code and Codex. Sign in to the CLI on the host with
your own account. Use the matching Compose file to share its writable login
directory with the container.

```sh
docker compose -f docker-compose.yml -f docker-compose.claude.yml up --build -d
# Or, for Codex
docker compose -f docker-compose.yml -f docker-compose.codex.yml up --build -d
```

The Claude override mounts `~/.claude`. The Codex override mounts `~/.codex`.
Set `COSMORIN_CLAUDE_DIR` or `COSMORIN_CODEX_DIR` for another directory, or use
both override files to share both. The CLI can refresh credentials in the
shared directory. A login held in a host keychain is unavailable inside the
Linux container. For that case, point the override at a separate directory you
own and run `claude auth login` or `codex login --device-auth` with
`docker compose exec cosmorin` and the same Compose files.

For an additional CLI configured to use a directory under `~/.config`, add a
writable bind mount for that CLI’s subdirectory in your own Compose override.
This example mounts `~/.config/vendor-cli`.

```yaml
services:
  cosmorin:
    volumes:
      - type: bind
        source: "${HOME}/.config/vendor-cli"
        target: /var/lib/cosmorin-cli/.config/vendor-cli
        bind:
          create_host_path: false
```

In **Settings → Brains**, select the CLI you authenticated, test its connection,
and set it as the default for a new chat. Compose commands that manage the
service should use the same set of override files.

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
docker compose -f docker-compose.yml -f docker-compose.local-llm.yml up -d
```

The model server must listen on an address reachable from the Docker bridge.
On Linux, a service listening only on the host’s loopback needs a listener or
relay on the bridge-facing interface. Docker Desktop provides the
`host.docker.internal` hostname. Run `orch doctor` in the container to check
that the model list is reachable, then select the local brain for chat.

## Open the app from your phone

On the host, run `tailscale serve --bg 8000` using the published port you chose.
Open the HTTPS URL it reports from your phone on the same tailnet, and sign in
with the Cosmorin token.

The bundled article workflow uses bubblewrap for offline helpers. Check the
L1 result in `orch doctor` to see whether your Docker environment permits the
required namespaces.
