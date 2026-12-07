# SPDX-License-Identifier: Apache-2.0
"""Read and validate the edition profile before loading runtime settings."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
import re
import tomllib
import unicodedata

from .schema import Invalid, mapping


SCHEMA = "cosmorin.profile/1"
ROOT = Path(__file__).resolve().parents[1]
PROFILE_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
DELEGATIONS = ("search", "write", "review", "codex", "claude")
COMPONENTS = (
    "chat", "brain_selector", "workflows", "packs", "gateway", "egress_policy", "secret_mode",
    "router", "production_storage", "sprite", "smm",
)
TABLES = {
    "components": dict.fromkeys(COMPONENTS, bool) | {"delegation": list, "usage_readers": list},
    "feature_flags": {
        "router.mode": str, "debug.capture_reasoning": bool, "secret.requires_local_brain": bool,
        "styles.file_egress": bool, "brains.presets": list, "packs.trust_unverified": str, "packs.catalogs": list,
    },
    "workflows": {"bundled_packs": list, "platform": list, "templates_dir": bool},
    "data_exclusions": {"forbid_paths": list, "forbid_imports": bool},
    "snapshot": {"include": list, "exclude": list, "transforms": dict},
}
TOP = dict.fromkeys(("schema", "id", "edition", "description"), str) | dict.fromkeys(
    (*TABLES, "assets", "defaults"), dict
)
AUTH_PATHS = re.compile(r"(?:\.claude/\.credentials|\.codex/auth\.json|\.gemini/oauth)", re.IGNORECASE)


def fields(value, expected, at):
    value = mapping(value, at)
    for key, item in value.items():
        if key not in expected:
            raise Invalid(f"{at}: unknown key {key}")
        kind = expected[key]
        if type(item) is not kind or (kind is str and not item.strip()):
            raise Invalid(f"{at}.{key}: expected {kind.__name__}")
        if kind is list and (any(not isinstance(entry, str) or not entry.strip() for entry in item)
                             or len(item) != len(set(item))):
            raise Invalid(f"{at}.{key}: expected unique nonempty strings")
    return value


def relative_path(value, at):
    path = PurePosixPath(value)
    if (path.is_absolute() or not path.parts or ".." in path.parts or "\\" in value or "\0" in value
            or value.startswith("~")):
        raise Invalid(f"{at}: expected a relative path inside the project")
    return path


@dataclass(frozen=True)
class Profile:
    source: Path
    sha256: str
    data: dict

    def enabled(self, component):
        return self.data.get("components", {}).get(component) is True

    def choices(self, component):
        return self.data.get("components", {}).get(component, [])

    def templates_enabled(self):
        return self.enabled("workflows") and self.data.get("workflows", {}).get("templates_dir", True)

    def workflow_enabled(self, name):
        if name.startswith("delegate-"):
            platform = self.data.get("workflows", {}).get("platform")
            return (name.removeprefix("delegate-") in self.choices("delegation")
                    and (platform is None or name in platform))
        return self.enabled("workflows") and all(
            not name.startswith(f"{component}-") or self.enabled(component) for component in ("sprite", "smm")
        )

    def capability_enabled(self, identity):
        return self.enabled("gateway") and all(
            not identity.startswith(f"{component}.") or self.enabled(component) for component in ("sprite", "smm")
        )

    def view(self):
        return {key: self.data[key] for key in ("schema", "id", "edition", "description")} | {
            "sha256": self.sha256,
            "components": {name: self.enabled(name) for name in COMPONENTS} | {
                name: self.choices(name) for name in ("delegation", "usage_readers")
            },
        }


def read_profile(path):
    path = Path(path).expanduser().resolve()
    body = path.read_bytes()
    try:
        data = fields(tomllib.loads(body.decode("utf-8")), TOP, "profile")
    except (tomllib.TOMLDecodeError, UnicodeError) as error:
        raise Invalid(f"invalid profile TOML: {error}") from error
    if data.get("schema") != SCHEMA:
        raise Invalid(f"profile.schema: expected {SCHEMA}")
    if not PROFILE_ID.fullmatch(data.get("id", "")):
        raise Invalid("profile.id: invalid identifier")
    if data.get("edition") not in {"dev", "public"}:
        raise Invalid("profile.edition: expected dev or public")
    for key, expected in TABLES.items():
        fields(data.get(key, {}), expected, key)
    data.setdefault("description", data["id"])
    flags = data.get("feature_flags", {})
    if data["edition"] == "public" and flags.get("secret.requires_local_brain") is not True:
        raise Invalid("public profile requires secret.requires_local_brain = true")
    for table, key, accepted in (
        ("components", "delegation", DELEGATIONS),
        ("components", "usage_readers", ("codex", "agy", "claude")),
        ("workflows", "platform", tuple(f"delegate-{name}" for name in DELEGATIONS)),
        ("data_exclusions", "forbid_paths", ("production.mount",)),
    ):
        if set(data.get(table, {}).get(key, [])) - set(accepted):
            raise Invalid(f"{table}.{key}: unknown entry")
    if flags.get("router.mode", "off") not in {"off", "shadow", "active"}:
        raise Invalid("feature_flags.router.mode: expected off, shadow, or active")
    for name, asset in data.get("assets", {}).items():
        relative_path(name, "asset name")
        fields(asset, {"path": str, "license": str}, f"assets.{name}")
        if asset.keys() != {"path", "license"} or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+-]*", asset["license"]):
            raise Invalid(f"assets.{name}: expected path and license identifier")
        relative_path(asset["path"], f"assets.{name}.path")
    snapshot = data.get("snapshot", {})
    if any(not isinstance(value, str) or not value.strip() for value in snapshot.get("transforms", {}).values()):
        raise Invalid("snapshot.transforms: expected transform names")
    for key in ("include", "exclude", "transforms"):
        for value in snapshot.get(key, ()):
            relative_path(value, f"snapshot.{key}")
    return Profile(path, sha256(body).hexdigest(), data)


def load_profile(selector=None, *, config_path=None):
    local = Path(config_path).expanduser().resolve().parent if config_path is not None else None
    profiles = ROOT / "profiles"
    if selector is None:
        selector = "dev" if (profiles / "dev.profile.toml").is_file() else "public"
    if not PROFILE_ID.fullmatch(str(selector)):
        return read_profile(selector)
    search = [local / "profiles", profiles] if local is not None else [profiles]
    for directory in search:
        path = directory / f"{selector}.profile.toml"
        if path.is_file():
            profile = read_profile(path)
            if profile.data["id"] != selector:
                raise Invalid(f"profile.id must match the selected ID {selector}")
            return profile
    raise Invalid(f"profile not found: {selector}")


def check_profile(path, *, root=ROOT, private_terms=None):
    profile = read_profile(path)
    root = Path(root).resolve()
    for name, entry in profile.data.get("assets", {}).items():
        asset = (root / entry["path"]).resolve()
        if not asset.is_relative_to(root) or not asset.is_file():
            raise Invalid(f"assets.{name}: file missing inside project")
        license_id = entry["license"]
        license_file = (root / "LICENSES" / f"{license_id}.txt").resolve()
        if not license_file.is_relative_to(root) or not license_file.is_file():
            raise Invalid(f"assets.{name}: license file missing")
    for pack in profile.data.get("workflows", {}).get("bundled_packs", []):
        if not re.fullmatch(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+", pack):
            raise Invalid("workflows.bundled_packs: invalid pack ID")
        packs = root / "packs"
        if not any(item.resolve().is_relative_to(packs.resolve()) and (item.is_dir() or item.is_file())
                   for item in (packs / pack, packs / pack.rsplit(".", 1)[-1], packs / f"{pack}.cosmopack")):
            raise Invalid(f"workflows.bundled_packs: pack missing: {pack}")
    snapshot = profile.data.get("snapshot", {})
    from .config import DEFAULT_CONFIG, read_egress_patterns

    patterns = read_egress_patterns(DEFAULT_CONFIG.parent / "egress-deny.txt")
    if private_terms is None:
        private_terms = Path.home() / ".config/orch/scrub-terms.txt"
    terms = []
    if snapshot and private_terms.is_file():
        terms = [unicodedata.normalize("NFKC", line.strip()).casefold()
                 for line in private_terms.read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
    for key in ("include", "exclude", "transforms"):
        for value in snapshot.get(key, ()):
            clean = unicodedata.normalize("NFKC", value)
            if (AUTH_PATHS.search(clean) or any(pattern.search(clean) for _, pattern in patterns)
                    or any(term in clean.casefold() for term in terms)):
                raise Invalid(f"snapshot.{key}: entry failed the leak check")
    return profile
