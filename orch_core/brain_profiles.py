# SPDX-License-Identifier: Apache-2.0
"""Chat brain profiles stored in orch.toml."""

from dataclasses import asdict, dataclass
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
from shutil import which
import stat
from tempfile import NamedTemporaryFile
import tomllib
from urllib.parse import urlsplit

from .adapter import API_WORKERS, LUNA
from .brain_cli import validate_cli
from .schema import Invalid, mapping

LOCAL = "local"
AUTO_CLI = "cli:auto"
ID_PATTERN = r"[a-z][a-z0-9_-]{0,63}"
API_FIELDS = {"base_url", "model", "credential_env", "credential_file", "stream"}
CLI_FIELDS = {"cli", "model", "effort"}


class ProfileError(Invalid):
    def __init__(self, status, code):
        self.status = status
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Profile:
    id: str
    display_name: str
    type: str
    model: str | None = None
    base_url: str | None = None
    credential_env: str | None = None
    credential_file: str | None = None
    stream: bool | None = None
    cli: str | None = None
    effort: str | None = None

    @property
    def available(self):
        return self.type in {"api", "cli"}

    @property
    def preset(self):
        preset = CLI_PRESETS.get(self.id)
        return preset is not None and self.cli == preset.cli

    @property
    def loopback(self):
        if not self.base_url:
            return False
        try:
            return ip_address(urlsplit(self.base_url).hostname).is_loopback
        except ValueError:
            return False

    def settings(self):
        return {key: value for key, value in asdict(self).items() if key != "id" and value is not None}

    def summary(self):
        return {"id": self.id, "display_name": self.display_name, "type": self.type,
                "model": self.model, "available": self.available}

    def credentials(self, config_path):
        if self.credential_env:
            value = os.environ.get(self.credential_env, "")
        elif self.credential_file:
            path = config_path.parent / Path(self.credential_file).expanduser()
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as file:
                    info = os.fstat(file.fileno())
                    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
                        raise ProfileError(422, "provider_key_file_permissions")
                    value = file.read(8193).decode("ascii").rstrip("\r\n")
            except (OSError, UnicodeError, RuntimeError):
                raise ProfileError(422, "provider_credential_unavailable") from None
        else:
            return None
        if not re.fullmatch(r"[!-~]{1,8192}", value):
            raise ProfileError(422, "provider_credential_unavailable")
        return value


# The first installed preset supplies the shipped default.
CLI_PRESETS = {
    profile.id: profile for profile in (
        Profile("codex-luna", "Codex · Luna", "cli", model=LUNA, cli="codex"),
        Profile("claude-haiku", "Claude Code · Haiku", "cli", model="haiku", cli="claude"),
        Profile("agy-hydrogen", "Antigravity · Hydrogen", "cli", model="gemini-4-hydrogen-low", cli="agy"),
    )
}


def local_profile(config):
    return Profile(LOCAL, config.model_label, "api", config.strata_model, config.strata_url)


def profile_id(value):
    if not isinstance(value, str) or not re.fullmatch(ID_PATTERN, value):
        raise Invalid("provider id must match " + ID_PATTERN)
    return value


def parse_profile(identity, fields):
    profile_id(identity)
    if identity in {LOCAL, "default"}:
        raise Invalid("provider id is reserved")
    fields = mapping(fields, "provider profile")
    kind = fields.get("type")
    type_fields = API_FIELDS if kind == "api" else CLI_FIELDS if kind == "cli" else set()
    if not type_fields or fields.keys() - ({"display_name", "type"} | type_fields):
        raise Invalid("invalid provider profile fields")
    for key, value in fields.items():
        if key != "stream" and (not isinstance(value, str) or not value.strip() or len(value) > 2048
                                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise Invalid(f"provider {key} must be a nonempty string without control characters")
    if "display_name" not in fields:
        raise Invalid("provider display_name is required")
    if kind == "cli":
        validate_cli(fields.get("cli"), fields.get("model"), fields.get("effort"))
    else:
        endpoint = fields.get("base_url", "")
        try:
            url = urlsplit(endpoint)
            valid_url = (url.scheme in ("http", "https") and url.hostname and not url.username
                         and url.password is None and not url.query and not url.fragment
                         and url.port != 0 and not re.search(r"[\s\\?#]|[^!-~]", endpoint)
                         and "@" not in url.netloc)
        except ValueError:
            valid_url = False
        if not valid_url or not fields.get("model"):
            raise Invalid("API provider requires an HTTP(S) base_url without userinfo, query or fragment, and a model")
        if "stream" in fields and type(fields["stream"]) is not bool:
            raise Invalid("provider stream must be a boolean")
        if "credential_env" in fields and ("credential_file" in fields or
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", fields["credential_env"])):
            raise Invalid("provider credentials require one environment variable name or key file")
    return Profile(identity, **fields)


@dataclass
class Catalog:
    default_setting: str
    local: Profile
    installed_presets: dict[str, Profile]
    configured: dict[str, Profile]

    @property
    def profiles(self):
        return {LOCAL: self.local} | self.installed_presets | {
            identity: profile for identity, profile in self.configured.items()
            if not profile.preset or identity in self.installed_presets
        }

    @property
    def default(self):
        profiles = self.profiles
        if self.default_setting == AUTO_CLI:
            return next((identity for identity in self.installed_presets
                         if profiles[identity].preset), LOCAL)
        if self.default_setting in CLI_PRESETS and self.default_setting not in profiles:
            return LOCAL
        return self.default_setting

    def get(self, identity):
        profile_id(identity)
        try:
            return self.profiles[identity]
        except KeyError:
            raise ProfileError(404, "provider_not_found") from None


def catalog(raw, local, installed_presets):
    values = mapping(raw.get("providers", {}), "providers")
    default = values.get("default", LOCAL)
    if default != AUTO_CLI:
        profile_id(default)
    configured = {identity: parse_profile(identity, fields)
                  for identity, fields in values.items() if identity != "default"}
    result = Catalog(default, local, installed_presets, configured)
    if not result.get(result.default).available:
        raise ProfileError(422, "provider_unavailable")
    return result


def workflow_api_profile(config, kind):
    raw = tomllib.loads(config.source.read_text(encoding="utf-8"))
    fields = raw.get("providers", {}).get(kind)
    if fields is None:
        raise ProfileError(422, "workflow_api_provider_unconfigured")
    profile = parse_profile(kind, fields)
    endpoint = urlsplit(profile.base_url or "")
    if (profile.type != "api" or endpoint.scheme != "https" or endpoint.hostname != API_WORKERS[kind]
            or endpoint.port not in (443, None) or endpoint.path.rstrip("/") != "/v1"
            or not (profile.credential_file or profile.credential_env)):
        raise ProfileError(422, "workflow_api_provider_invalid")
    return profile


def router_profile(catalog, identity):
    profile = catalog.get(identity)
    if profile.type != "api" or not profile.loopback:
        raise Invalid("router.classifier.provider_id must name a loopback API provider")
    return profile


class ProfileSettings:
    def __init__(self, config):
        self.path = config.source
        self.local = local_profile(config)
        self.adapter_path = config.adapter_path
        self.router_id = config.router.classifier.provider_id if config.profile.enabled("router") else None
        self.router = router_profile(self.read(), self.router_id) if self.router_id is not None else None

    def read(self):
        installed = {identity: profile for identity, profile in CLI_PRESETS.items()
                     if which(profile.cli, path=self.adapter_path)}
        return catalog(tomllib.loads(self.path.read_text(encoding="utf-8")), self.local, installed)

    def save(self, current):
        """Replace only the root providers table, preserving unrelated settings and comments."""
        original = self.path.read_bytes().decode("utf-8")
        preserved = without_providers(original)
        newline = "\r\n" if "\r\n" in original else "\n"
        lines = ["[providers]", f"default = {toml_value(current.default_setting)}"]
        for identity, profile in current.configured.items():
            lines += ["", f"[providers.{identity}]",
                      *(f"{key} = {toml_value(value)}" for key, value in profile.settings().items())]
        updated = (preserved.rstrip("\r\n") + newline * 2 if preserved else "") + newline.join(lines) + newline
        before, after = tomllib.loads(original), tomllib.loads(updated)
        before.pop("providers", None)
        if catalog(after, self.local, current.installed_presets) != current:
            raise Invalid("provider configuration could not be serialized")
        after.pop("providers", None)
        if before != after:
            raise Invalid("provider configuration would change unrelated settings")
        with NamedTemporaryFile(dir=self.path.parent, prefix=".orch-providers-", delete=False) as file:
            tmp = Path(file.name)
            try:
                os.fchmod(file.fileno(), stat.S_IMODE(self.path.stat().st_mode))
                file.write(updated.encode("utf-8"))
                file.flush()
                os.fsync(file.fileno())
                os.replace(tmp, self.path)
            finally:
                tmp.unlink(missing_ok=True)


def without_providers(source):
    # Parse complete statements so headers inside multiline strings or arrays
    # cannot be mistaken for real headers. A header changes the scope of the following keys.
    preserved, pending = [], []
    scope = None
    for line in source.splitlines(keepends=True):
        if not pending and (not line.strip() or line.lstrip().startswith("#")):
            if scope != "providers":
                preserved.append(line)
            continue
        pending.append(line)
        statement = "".join(pending)
        try:
            parsed = tomllib.loads(statement)
        except tomllib.TOMLDecodeError:
            continue
        root = next(iter(parsed))
        if statement.lstrip().startswith("["):
            scope = root
        if scope != "providers" and (scope is not None or root != "providers"):
            preserved.append(statement)
        pending.clear()
    if pending:
        raise Invalid("provider configuration could not be read")
    return "".join(preserved)


def toml_value(value):
    return json.dumps(value, ensure_ascii=False)
