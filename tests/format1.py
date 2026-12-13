"""Vault files in format 1, the format before items had coordinates, for tests of the migration.

Written from the description of format 1 (docs/vault.md before format 2), with the encryption
library directly, so that a mistake in privfill's own reading of format 1 is not repeated here.
Only the wrapping of the data key is borrowed from privfill: it did not change between formats.
tests/fixtures/format1/ holds a vault written by privfill itself before format 2.
Fake data only.
"""
import base64
import json
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "format1")
UPDATED = "2026-01-02T03:04:05Z"


def b64(data):
    return base64.b64encode(data).decode("ascii")


def bound(*parts):
    return json.dumps(["privfill", 1, *parts], ensure_ascii=True, separators=(",", ":")).encode("ascii")


def write_format1(path, items, unlock, levels=None, version=3):
    """Write a format 1 vault holding items [(name, type, value)] to path, its key wrapped by unlock.

    levels gives some items a stored sensitivity. Returns the vault identity.
    """
    key, vault_id = os.urandom(32), os.urandom(16).hex()
    vault = {"privfill_vault": 1, "id": vault_id, "version": version, "unlock": [unlock.wrap(key, vault_id)], "items": []}
    for name, type_, value in items:
        entry = {"name": name, "type": type_, "updated": UPDATED}
        if levels and name in levels:
            entry["sensitivity"] = levels[name]
        nonce = os.urandom(12)
        entry.update(nonce=b64(nonce), ciphertext=b64(AESGCM(key).encrypt(
            nonce, value.encode("utf8"), bound("item", vault_id, name, type_, UPDATED))))
        vault["items"].append(entry)
    manifest = [[e[k] for k in ("name", "type", "updated", "nonce", "ciphertext")]
                + ([e["sensitivity"]] if "sensitivity" in e else []) for e in vault["items"]]
    unlock_text = json.dumps(vault["unlock"], sort_keys=True, ensure_ascii=True)
    nonce = os.urandom(12)
    vault["seal"] = {"nonce": b64(nonce), "tag": b64(AESGCM(key).encrypt(
        nonce, b"", bound("seal", vault_id, version, unlock_text, manifest)))}
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "w", encoding="utf8") as f:
        json.dump(vault, f, ensure_ascii=False, indent=1)
    os.chmod(path, 0o600)
    return vault_id


def fixture():
    """The fixture's passphrase, items [(name, type, value)] and a grant tag made before format 2."""
    with open(os.path.join(FIXTURE, "values.json"), encoding="utf8") as f:
        data = json.load(f)
    return data["passphrase"], [tuple(i) for i in data["items"]], data["tag"], data["tag_parts"]
