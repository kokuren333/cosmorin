# SPDX-License-Identifier: Apache-2.0
"""Project-local runtime settings and quota pools."""

from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import logging
import os
import re
import tomllib
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .profile import Profile, load_profile
from .production import ProductionStorage
from .router import settings as router_settings
from .schema import Invalid, finite_number, mapping, parse_json

if TYPE_CHECKING:
    from .engine_power import LocalControl


LOG = logging.getLogger(__name__)


DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config/orch.toml"
DEFAULT_MODEL_STATE = DEFAULT_CONFIG.parents[1] / "data/model-state.json"


def read_document(path, *, body=None, max_yaml_size=None):
    if body is None:
        body = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return parse_json(body)
    if path.suffix not in {".yaml", ".yml"}:
        raise Invalid(f"{path}: expected .json, .yaml, or .yml")
    try:
        import yaml
    except ImportError as error:
        raise Invalid("YAML needs PyYAML in the project venv; JSON is also supported") from error

    sizes = {}

    class Loader(yaml.SafeLoader):
        # Workflow YAML uses true/false booleans and an ordinary "on" key.
        yaml_implicit_resolvers = {
            prefix: [item for item in resolvers if item[0] != "tag:yaml.org,2002:bool"]
            for prefix, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }

        def compose_node(self, parent, index):
            alias = max_yaml_size is not None and self.check_event(yaml.AliasEvent)
            node = super().compose_node(parent, index)
            if max_yaml_size is None:
                return node
            if alias:
                if node not in sizes:
                    raise Invalid("recursive workflow YAML alias")
                return node
            if isinstance(node, yaml.ScalarNode):
                size = len(node.value)
            elif isinstance(node, yaml.SequenceNode):
                size = sum(sizes[item] for item in node.value)
            else:
                size = sum(sizes[key] + sizes[value] for key, value in node.value)
            if size + 1 > max_yaml_size:
                raise Invalid("expanded workflow YAML is too large")
            sizes[node] = size + 1
            return node

        def construct_mapping(self, node, deep=False):
            self.flatten_mapping(node)
            result = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str) or key in result:
                    raise Invalid(f"{path}:{key_node.start_mark.line + 1}: invalid or duplicate key")
                result[key] = self.construct_object(value_node, deep=deep)
            return result

    Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(true|false)$", re.I), "tTfF")
    try:
        return yaml.load(body, Loader=Loader)
    except yaml.YAMLError as error:
        raise Invalid(f"{path}: {error}") from error


@dataclass(frozen=True)
class Pool:
    concurrency: int


@dataclass(frozen=True)
class Config:
    source: Path
    data: Path
    templates: Path
    styles: Path
    orch_tools: Path
    strata_url: str
    strata_model: str
    generation_cap: int
    egress_deny: tuple[tuple[str, re.Pattern], ...]
    concurrency: int
    tick_s: float
    terminate_grace_s: float
    default_timeout_s: int
    provider_retry_s: float
    adapter_path: str
    adapter_lang: str
    pools: dict[str, Pool]
    server_host: str
    server_port: int
    auth_token: str = field(repr=False)
    chat_daily_calls: int
    chat_search_timeout_s: int
    ui_default_mode: str = "normal"
    approval_ttl_hours: float = 24
    escalation_approval_required: bool = True
    chat_ref_budget_chars: int = 12000
    chat_context_limit: int | None = None
    config_digests: dict = field(default_factory=dict)
    production_storage: ProductionStorage | None = None
    gpu_codec_allowed: bool = False
    gpu_compute_allowed: bool = False
    policy_path: Path | None = None
    ui_default_chat_mode: str = "manual"
    platform_root: Path | None = None
    delegation_profile: str = ""
    delegation_tools: dict = field(default_factory=dict)
    delegation_errors: list = field(default_factory=list)
    delegation_hints: list = field(default_factory=list)
    delegation_attach_budget: int = 24000
    egress_review: tuple = ()
    personal_terms: tuple = ()
    egress_approval: dict = field(default_factory=dict)
    egress_ttl_minutes: float = 30
    egress_keep: bool = False
    egress_retention_days: int = 90
    ui_model_label: str | None = None
    capture_reasoning: bool = False
    reasoning_extra_tokens: int = 8192
    reasoning_max_chars: int = 200000
    reasoning_retention_days: int = 7
    sprite_runner: Path | None = None
    chat_reasoning_effort: str = "medium"
    model_state_file: Path = DEFAULT_MODEL_STATE
    model_profiles_file: Path = DEFAULT_CONFIG.parent / "strata-model-profiles.json"
    router: router_settings.RouterSettings = field(default_factory=router_settings.RouterSettings)
    orch_assets: Path | None = None
    profile: Profile = field(default_factory=load_profile)
    workflow_configurations: dict = field(default_factory=dict)
    default_writer: dict | None = None
    local_engine_power: "LocalControl | None" = field(default=None, repr=False)

    @property
    def local_workflow_ready(self):
        import socket

        endpoint = urlsplit(self.strata_url)
        try:
            with socket.create_connection((endpoint.hostname, endpoint.port), timeout=0.15):
                return True
        except OSError:
            return False

    def capability_enabled(self, name, resources):
        from .job_contract import is_production

        return self.profile.capability_enabled(name) and (
            self.profile.enabled("production_storage") or not is_production(resources)
        )

    @property
    def model_label(self):
        if self.ui_model_label is not None:
            return self.ui_model_label
        qwen = re.match(r"qwen([\d.]+)(-\d+b)(-a\d+b)?(?=-|$)", self.strata_model, re.IGNORECASE)
        if qwen:
            series, size, active = qwen.groups()
            return f"Qwen{series}{size.upper()}{(active or '').upper()}"
        return self.strata_model


def positive(value, at, *, integer=False):
    if not finite_number(value) or value <= 0 or integer and type(value) is not int:
        quantity = "integer" if integer else "number"
        raise Invalid(f"{at}: expected a positive {quantity}")
    return value


def read_pools(raw):
    if raw.get("on_provider_limit", "queue") != "queue":
        raise Invalid("quota.on_provider_limit: expected queue")
    pools = {}
    for name, definition in mapping(raw.get("pools"), "quota.pools").items():
        definition = mapping(definition, f"pool {name}")
        # Older configuration files may still contain call-count windows.
        pools[name] = Pool(positive(definition.get("concurrency"), name, integer=True))
    return pools


def read_egress_patterns(path):
    patterns = {}
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, expression = map(str.strip, line.partition("="))
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or name in patterns or not expression:
            raise Invalid(f"{path.name} line {line_number}: expected a unique name = pattern")
        try:
            patterns[name] = re.compile(expression)
        except re.error as error:
            raise Invalid(f"{path.name} line {line_number}: invalid pattern") from error
    return tuple(patterns.items())


def load_config(path=DEFAULT_CONFIG, *, data=None, profile=None):
    from . import egress, modes, platform
    path = Path(path).resolve()
    selected_profile = load_profile(profile, config_path=path)
    with path.open("rb") as file:
        raw = tomllib.load(file)
        power_settings = (os.fstat(file.fileno()) if path.name == "local.toml" and path.parent.name == "config"
                          and selected_profile.data["edition"] == "public" and "engine_power" in raw else None)
    paths = mapping(raw.get("paths"), "paths")
    configurations = mapping(raw.get("workflow_configurations", {}), "workflow_configurations")
    if any(value not in ("auto", "basic", "recommended", "advanced") for value in configurations.values()):
        raise Invalid("workflow_configurations: expected a configuration name")
    brains = mapping(raw.get("brains", {}), "brains")
    default_writer = brains.get("default_writer", selected_profile.data.get("defaults", {}).get("brains.default_writer"))
    runner = mapping(raw.get("runner"), "runner")
    environment = mapping(raw.get("adapter_env"), "adapter_env")
    server = mapping(raw.get("server", {}), "server")
    if path != DEFAULT_CONFIG:
        with DEFAULT_CONFIG.open("rb") as file:
            defaults = tomllib.load(file)
        server_defaults = defaults["server"]
        if any(server.get(key, server_defaults[key]) != server_defaults[key] for key in ("strata_model", "strata_url")):
            server_defaults.pop("chat_context_limit", None)
        server = server_defaults | server
        for key in ("styles", "egress_deny"):
            paths.setdefault(key, str(DEFAULT_CONFIG.parent / defaults["paths"][key]))
        if "model_state_file" in defaults["paths"]:
            model_state = Path(defaults["paths"]["model_state_file"]).expanduser()
            paths.setdefault("model_state_file", str(DEFAULT_CONFIG.parent / model_state))
        if "sprite_runner" in defaults["paths"]:
            paths.setdefault("sprite_runner", defaults["paths"]["sprite_runner"])

    def setting_path(key):
        value = paths.get(key)
        if not isinstance(value, str) or not value:
            raise Invalid(f"paths.{key}: expected a path")
        return (path.parent / Path(value).expanduser()).resolve()

    for key in ("path", "lang"):
        if not isinstance(environment.get(key), str) or not environment[key]:
            raise Invalid(f"adapter_env.{key}: expected a string")

    docker_bind = os.environ.get("COSMORIN_DOCKER_BIND")
    docker = selected_profile.data["edition"] == "public" and docker_bind == "0.0.0.0"
    host = server.get("host")
    if host != "127.0.0.1" and not (docker and host == docker_bind):
        raise Invalid("server.host: expected 127.0.0.1")

    strata = server.get("strata_url")
    local_hosts = r"127\.0\.0\.1|host\.docker\.internal" if docker else r"127\.0\.0\.1"
    endpoint = re.fullmatch(rf"http://(?:{local_hosts}):([0-9]{{1,5}})(?:/v1)?", strata) if isinstance(strata, str) else None
    if endpoint is None or not 1 <= int(endpoint[1]) <= 65535:
        allowed = "loopback or Docker host gateway" if docker else "loopback"
        raise Invalid(f"server.strata_url: expected a {allowed} HTTP endpoint")

    port = server.get("port")
    if type(port) is not int or not 0 <= port <= 65535:
        raise Invalid("server.port: expected a valid TCP port")
    if docker:
        host = docker_bind
        docker_port = os.environ.get("COSMORIN_DOCKER_PORT")
        if docker_port is not None:
            if not re.fullmatch(r"[0-9]{1,5}", docker_port) or not 1 <= int(docker_port) <= 65535:
                raise Invalid("COSMORIN_DOCKER_PORT: expected a TCP port from 1 to 65535")
            port = int(docker_port)
    token = mapping(raw.get("auth", {}), "auth").get("token", "")
    if not isinstance(token, str):
        raise Invalid("auth.token: expected a string")
    ui = mapping(raw.get("ui", {}), "ui")
    ui_mode = ui.get("default_mode", "normal")
    if ui_mode not in ("normal", "secret"):
        raise Invalid("ui.default_mode: expected normal or secret")
    ui_label = ui.get("model_label")
    if ui_label is not None and (not isinstance(ui_label, str) or not ui_label.strip()):
        raise Invalid("ui.model_label: expected a nonempty string")
    debug = mapping(raw.get("debug", {}), "debug")
    for key in ("capture_reasoning", "capture_reasoning_runs"):
        if type(debug.get(key, False)) is not bool:
            raise Invalid(f"debug.{key}: expected a boolean")
    if debug.get("capture_reasoning_runs", False):
        raise Invalid("debug.capture_reasoning_runs: setting_not_available")
    ui_chat_mode = ui.get("default_chat_mode", "secret" if ui_mode == "secret" else "manual")
    if ui_chat_mode not in modes.MODES:
        raise Invalid("ui.default_chat_mode: expected auto, manual, or secret")
    quota = mapping(read_document(setting_path("quota")), "quota")
    chat = mapping(quota.get("delegation", quota.get("chat", {})), "quota.delegation")
    per_turn_once = chat.get("per_turn", chat.get("per_turn_once", 1))
    if type(per_turn_once) is not int or per_turn_once != 1:
        raise Invalid("quota.delegation.per_turn: expected 1")
    query_format = server.get("chat_query_format", "json_schema")
    if query_format != "json_schema":
        raise Invalid("server.chat_query_format: expected json_schema")
    chat_reasoning_effort = server.get("chat_reasoning_effort", Config.chat_reasoning_effort)
    if chat_reasoning_effort not in ("low", "medium", "high", "xhigh"):
        raise Invalid("server.chat_reasoning_effort: expected low, medium, high, or xhigh")
    model = server.get("strata_model")
    if not isinstance(model, str) or not model:
        raise Invalid("server.strata_model: expected a model name")
    context_limit = server.get("chat_context_limit")
    if context_limit is not None:
        context_limit = positive(context_limit, "server.chat_context_limit", integer=True)

    policy_path = setting_path("policy") if "policy" in paths else path.parent / "policy.toml"
    if "policy" not in paths and not policy_path.exists():
        policy_path = DEFAULT_CONFIG.parent / "policy.toml"
    policy_body = policy_path.read_bytes()
    policy = tomllib.loads(policy_body.decode())
    if policy.get("chat_mode_floor", "auto") not in modes.MODES:
        raise Invalid("policy.chat_mode_floor: expected auto, manual, or secret")
    approval = mapping(mapping(policy.get("egress", {}), "policy.egress").get("approval", {}), "egress.approval")
    reasons = {"attachments", "context_brief", "review_target", "screen_review", "private_taint", "budget"}
    for key in ("auto", "manual", "floor"):
        if key in approval and (not isinstance(approval[key], list)
                                or any(not isinstance(reason, str) or reason not in reasons for reason in approval[key])):
            raise Invalid(f"egress.approval.{key}: invalid reasons")
    egress_raw = mapping(raw.get("egress", {}), "egress")
    keep = egress_raw.get("egress_log_keep_after_delete", False)
    if type(keep) is not bool:
        raise Invalid("egress_log_keep_after_delete must be boolean")
    delegation_path = setting_path("delegation") if "delegation" in paths else path.parent / "delegation.toml"
    if "delegation" not in paths and not delegation_path.exists():
        delegation_path = DEFAULT_CONFIG.parent / "delegation.toml"
    delegation_body = delegation_path.read_bytes()
    delegation = tomllib.loads(delegation_body.decode())
    delegation_profile, tools, errors, hints = platform.settings(delegation)
    tools = {name: tool for name, tool in tools.items() if name in selected_profile.choices("delegation")}
    router = raw.get("router")
    if not selected_profile.enabled("router"):
        if isinstance(router, dict) and router.get("mode", "off") != "off":
            LOG.warning("profile disables the configured router")
        router = None
    production = raw.get("production")
    if not selected_profile.enabled("production_storage"):
        if production:
            LOG.warning("profile disables the configured production storage")
        production = None
    review_path = setting_path("egress_review") if "egress_review" in paths else path.parent / "egress-review.txt"
    if "egress_review" not in paths and not review_path.exists():
        review_path = DEFAULT_CONFIG.parent / "egress-review.txt"
    personal_path = setting_path("personal_terms") if "personal_terms" in paths else path.parent / "personal-terms.txt"
    gateway_policy = mapping(policy.get("gateway", {}), "policy.gateway")
    if gateway_policy.get("secret_scopes", ["local-host"]) != ["local-host"]:
        raise Invalid("policy.gateway.secret_scopes must be [local-host] in S1")
    for key in ("gpu_codec_allowed", "gpu_compute_allowed"):
        if type(gateway_policy.get(key, False)) is not bool:
            raise Invalid(f"policy.gateway.{key} must be boolean")
    floor = {"escalation", "budget", "workflow_activation", "publish", "deploy", "irreversible"}
    required = policy.get("approval_required", sorted(floor))
    if not isinstance(required, list) or any(not isinstance(item, str) for item in required) or set(required) != floor:
        raise Invalid("policy.approval_required: required platform approval floor")
    ttl = positive(policy.get("approval_ttl_hours", 24), "policy.approval_ttl_hours")
    positive(ttl * 3600, "policy approval TTL in seconds")
    digests = {"profile": selected_profile.sha256,
               "delegation.toml": sha256(delegation_body).hexdigest(),
               "egress-review.txt": sha256(review_path.read_bytes()).hexdigest(),
               "policy.toml": sha256(policy_body).hexdigest(),
               "quota.yaml": sha256(setting_path("quota").read_bytes()).hexdigest(),
               "egress-deny.txt": sha256(setting_path("egress_deny").read_bytes()).hexdigest()}
    daily_calls = positive(chat.get("daily_calls", 40), "quota.chat.daily_calls", integer=True)
    runtime_data = Path(data).expanduser().resolve() if data is not None else setting_path("data")
    local_engine_power = None
    if power_settings is not None:
        from .engine_power import LocalControl

        local_engine_power = LocalControl.read(raw["engine_power"], path.parent, power_settings, strata)
    return Config(
        path,
        runtime_data,
        setting_path("templates"), setting_path("styles"), setting_path("orch_tools"),
        server["strata_url"], model, positive(server.get("generation_cap"), "server.generation_cap", integer=True),
        read_egress_patterns(setting_path("egress_deny")),
        positive(runner.get("concurrency"), "runner.concurrency", integer=True),
        positive(runner.get("tick_s"), "runner.tick_s"),
        positive(runner.get("terminate_grace_s"), "runner.terminate_grace_s"),
        positive(runner.get("default_timeout_s"), "runner.default_timeout_s", integer=True),
        positive(runner.get("provider_retry_s"), "runner.provider_retry_s"),
        ":".join(str(Path(item).expanduser()) for item in environment["path"].split(":")),
        environment["lang"], read_pools(quota), host, port, token,
        daily_calls,
        positive(server.get("chat_search_timeout_s", 300), "server.chat_search_timeout_s", integer=True),
        ui_mode, ttl,
        "escalation" in required,
        positive(server.get("chat_ref_budget_chars", 12000), "server.chat_ref_budget_chars", integer=True),
        context_limit, digests,
        ProductionStorage.read(production, path.parent),
        gateway_policy.get("gpu_codec_allowed", False),
        gateway_policy.get("gpu_compute_allowed", False),
        policy_path=policy_path,
        orch_assets=setting_path("orch_assets") if "orch_assets" in paths else setting_path("templates").parent / "assets",
        ui_default_chat_mode=ui_chat_mode,
        platform_root=setting_path("platform") if "platform" in paths else platform.ROOT,
        delegation_profile=delegation_profile,
        delegation_tools=tools,
        delegation_errors=errors,
        delegation_hints=hints,
        delegation_attach_budget=positive(delegation.get("delegation_attach_budget_chars", 24000),
                                          "delegation_attach_budget_chars", integer=True),
        egress_review=read_egress_patterns(review_path),
        personal_terms=egress.personal_terms(personal_path),
        egress_approval=approval,
        egress_ttl_minutes=positive(approval.get("egress_approval_ttl_minutes", 30), "egress_approval_ttl_minutes"),
        egress_keep=keep,
        egress_retention_days=positive(egress_raw.get("egress_log_retention_days", 90),
                                       "egress_log_retention_days", integer=True),
        ui_model_label=ui_label.strip() if ui_label is not None else None,
        capture_reasoning=debug.get("capture_reasoning", Config.capture_reasoning),
        reasoning_extra_tokens=positive(debug.get("reasoning_extra_tokens", Config.reasoning_extra_tokens),
                                        "debug.reasoning_extra_tokens", integer=True),
        reasoning_max_chars=positive(debug.get("reasoning_max_chars", Config.reasoning_max_chars),
                                     "debug.reasoning_max_chars", integer=True),
        reasoning_retention_days=positive(debug.get("reasoning_retention_days", Config.reasoning_retention_days),
                                         "debug.reasoning_retention_days", integer=True),
        sprite_runner=setting_path("sprite_runner") if selected_profile.enabled("sprite") and "sprite_runner" in paths else None,
        chat_reasoning_effort=chat_reasoning_effort,
        model_state_file=(setting_path("model_state_file") if "model_state_file" in paths
                          else runtime_data / DEFAULT_MODEL_STATE.name),
        model_profiles_file=setting_path("model_profiles_file") if "model_profiles_file" in paths else Config.model_profiles_file,
        router=router_settings.read(router, quota),
        profile=selected_profile, workflow_configurations=configurations, default_writer=default_writer,
        local_engine_power=local_engine_power,
    )
