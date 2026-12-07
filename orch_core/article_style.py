# SPDX-License-Identifier: Apache-2.0
"""Load the style asset owned by the Japanese research article workflow."""

from hashlib import sha256
import re

from .config import positive, read_document
from .schema import Invalid, mapping


WORKFLOW = "research-article-ja"
EXEMPLAR = re.compile(r"exemplars/[^/]+\.md")


def pack_file(root, relative):
    path = root / relative
    if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
        raise Invalid(f"style pack note: missing or invalid file {relative}")
    return path


def active_manifest(root):
    if (root / "pack.yaml").exists():
        pack = mapping(read_document(pack_file(root, "pack.yaml")), "note pack")
        version = positive(pack.get("active"), "note pack.active", integer=True)
        meta = mapping(read_document(pack_file(root, f"v{version}/meta.yaml")), "note pack version")
        return version, pack, meta

    # The parallel pack authoring order puts the active flag and file list in vN/pack.yaml.
    active = []
    for path in sorted(root.glob("v*/pack.yaml")):
        if not re.fullmatch(r"v[1-9][0-9]*", path.parent.name):
            continue
        pack = mapping(read_document(pack_file(root, path.relative_to(root))), "note pack version")
        if pack.get("active") is True:
            version = positive(pack.get("version"), "note pack.version", integer=True)
            if path.parent.name != f"v{version}":
                raise Invalid("style pack note: version does not match directory")
            active.append((version, pack, pack))
    if len(active) != 1:
        raise Invalid("style pack note: expected exactly one active version")
    return active[0]


def file_flags(manifest):
    entries = manifest.get("files", manifest.get("egress"))
    if isinstance(entries, list):
        files = {}
        for value in entries:
            entry = mapping(value, "style file")
            path = entry.get("path")
            if not isinstance(path, str) or path in files:
                raise Invalid("style pack note: expected unique file paths")
            files[path] = entry
        entries = files
    flags = {}
    for name, entry in mapping(entries, "style files").items():
        if name not in ("style.md", "thinking.md") and not EXEMPLAR.fullmatch(name):
            raise Invalid(f"style pack note: unexpected file {name}")
        flag = entry.get("egress") if isinstance(entry, dict) else entry
        if flag not in ("cloud", "local"):
            raise Invalid(f"style pack note: missing or invalid egress for {name}")
        flags[name] = flag
    if "style.md" not in flags:
        raise Invalid("style pack note: style.md is required")
    return flags


def load_pack(styles, name):
    selected = re.fullmatch(r"(note|starter)(?:@([1-9][0-9]*))?", name) if isinstance(name, str) else None
    if not selected or not (styles / selected[1]).is_dir():
        raise Invalid(f"unknown style pack {name!r}")
    root = styles / selected[1]
    if root.is_symlink():
        raise Invalid("style pack note: symlinked pack directory")
    if selected[2] is None:
        version, pack, manifest = active_manifest(root)
    else:
        version = int(selected[2])
        if (root / "pack.yaml").is_file():
            pack = mapping(read_document(pack_file(root, "pack.yaml")), "note pack")
            manifest = mapping(read_document(pack_file(root, f"v{version}/meta.yaml")), "note pack version")
        else:
            pack = manifest = mapping(read_document(pack_file(root, f"v{version}/pack.yaml")), "note pack version")
            if manifest.get("version") != version:
                raise Invalid("style pack note: version does not match directory")
    budget = positive(pack.get("budget_chars"), "note pack.budget_chars", integer=True)
    if selected[1] == "starter":
        files = manifest.get("files")
        if (not isinstance(files, list) or not all(isinstance(name, str) for name in files)
                or len(files) != len(set(files))):
            raise Invalid("starter style: expected unique file paths")
        flags = file_flags(dict(files=dict.fromkeys(files, "cloud")))
    else:
        flags = file_flags(manifest)
    folder = root / f"v{version}"
    files = {path.relative_to(folder).as_posix()
             for path in [*folder.glob("*.md"), *folder.glob("exemplars/*.md")]}
    if files != flags.keys():
        raise Invalid("style pack note: files must match manifest egress entries")
    ordered = [name for name in ("style.md", "thinking.md") if name in flags]
    ordered.extend(sorted(files - {"style.md", "thinking.md"}))
    bodies = {name: pack_file(root, f"v{version}/{name}").read_text(encoding="utf-8")
              for name in ordered}
    full = "\n\n".join(bodies.values())
    if len(full) > budget:
        raise Invalid(f"style pack note: {len(full)} characters exceed budget_chars {budget}")
    excluded = [name for name in ordered if flags[name] == "local"]
    public = "\n\n".join(bodies[name] for name in ordered if flags[name] == "cloud")
    return {
        "cloud": (public, rendered_params(version, public, excluded, pack=selected[1])),
        "local": (full, rendered_params(version, full, [], pack=selected[1])),
    }


def rendered_params(version, body, excluded, *, pack="note"):
    return {
        "style_pack": f"{pack}@v{version}",
        "style_sha": sha256(body.encode("utf-8")).hexdigest(),
        "style_excluded": excluded,
    }
