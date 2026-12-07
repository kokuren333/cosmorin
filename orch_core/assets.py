# SPDX-License-Identifier: Apache-2.0
"""Register the bundled article character and character image uploads."""

from hashlib import sha256
from pathlib import Path
from struct import unpack_from
from time import time
from uuid import uuid4

from . import artifacts
from .workflow_contract import binary_signature


CHARACTER = "character-image"
PNG_MEDIA = "image/png"
BUNDLED = "asset:character-kuma-default"
MAX_IMAGE = 8 * 1024 * 1024
SCHEMA = """CREATE TABLE IF NOT EXISTS upload_keys (
    request_key TEXT PRIMARY KEY, artifact_id TEXT NOT NULL REFERENCES artifact_records(id) ON DELETE CASCADE
)"""


def valid_image(body):
    if not 33 <= len(body) <= MAX_IMAGE or not binary_signature("png", body):
        return False
    if body[8:16] != b"\x00\x00\x00\rIHDR":
        return False
    width, height = unpack_from(">II", body, 16)
    return 64 <= width <= 4096 and 64 <= height <= 4096


def ensure_bundled(store, db, asset_path):
    if asset_path is None:
        return
    path = Path(asset_path) / "character-kuma-default.png"
    if not path.is_file():
        return
    body = path.read_bytes()
    if not valid_image(body):
        raise ValueError("invalid bundled character PNG")
    digest = sha256(body).hexdigest()
    previous = db.execute("SELECT 1 FROM artifact_records WHERE lineage_id=? AND content_sha=?",
                          (BUNDLED, digest)).fetchone()
    if previous:
        return
    sha = store.put_artifact(db, body)
    artifacts.add_record(db, lineage=BUNDLED, kind=CHARACTER, media=PNG_MEDIA, label="既定キャラクター（くま）",
                         sha=sha, source_kind="chat", mode="normal", created_at=time())


def upload(store, db, body, request_key, label, chat_id):
    """Return the existing record for a repeated request, or None for a collision."""
    digest = sha256(body).hexdigest()
    previous = db.execute("SELECT a.* FROM upload_keys u JOIN artifact_records a ON a.id=u.artifact_id "
                          "WHERE u.request_key=?", (request_key,)).fetchone()
    if previous is not None:
        return previous if previous["content_sha"] == digest else None
    sha = store.put_artifact(db, body)
    record = artifacts.add_record(db, lineage=f"upload:{uuid4().hex}", kind=CHARACTER, media=PNG_MEDIA,
                                  label=label, sha=sha, source_kind="chat", mode="normal",
                                  created_at=time(), chat=chat_id)
    db.execute("INSERT INTO upload_keys VALUES (?,?)", (request_key, record["id"]))
    return record
