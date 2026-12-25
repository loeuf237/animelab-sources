#!/usr/bin/env python3
"""Self-contained static repository builder & verifier for `animelab-sources`.

Depends only on the Python standard library and `cryptography`.
Commands:
  - `validate`: Check all plugin manifests and Python AST syntax.
  - `build`: Package deterministic ZIPs, compute SHA-256 digests, sign with
    Ed25519 (`--sign-key` or `ANIMELAB_REPO_SIGNING_KEY`), and write `index.json`,
    `index.min.json`, `index.min.json.sig`, and `public_key.pem`.
  - `verify`: Verify `index.min.json.sig`, archive SHA-256 hashes, and all
    Ed25519 package signatures against a public key PEM file.
"""
from __future__ import annotations

import argparse
import ast
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import zipfile

_VALID_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_FIXED_ZIP_DATE = (2025, 1, 1, 0, 0, 0)


def _load_private_key(pem_bytes: bytes):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = serialization.load_pem_private_key(pem_bytes, password=None)
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise ValueError("Expected an Ed25519 private key in PEM format")
    return key


def _load_public_key(pem_bytes: bytes):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = serialization.load_pem_public_key(pem_bytes)
    if not isinstance(key, ed25519.Ed25519PublicKey):
        raise ValueError("Expected an Ed25519 public key in PEM format")
    return key


def _sign_hex_digest(digest_hex: str, priv_key) -> str:
    sig = priv_key.sign(digest_hex.encode("ascii"))
    return base64.b64encode(sig).decode("ascii")


def _verify_hex_digest(digest_hex: str, signature_b64: str, pub_key) -> bool:
    try:
        pub_key.verify(base64.b64decode(signature_b64), digest_hex.encode("ascii"))
        return True
    except Exception:
        return False


def _canonical_clean_manifest(raw: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in raw.items() if k not in ("sha256", "signature")}


def _iter_plugins(catalog_dir: Path):
    for section_name, expected_kind in (("sources", "source"), ("extractors", "extractor")):
        section_dir = catalog_dir / section_name
        if not section_dir.is_dir():
            continue
        for manifest_path in sorted(section_dir.glob("*/manifest.json")):
            plugin_dir = manifest_path.parent
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"{manifest_path}: root must be a JSON object")
            yield section_name, expected_kind, plugin_dir, manifest_path, raw


def _validate_manifest(
    section_name: str,
    expected_kind: str,
    plugin_dir: Path,
    manifest_path: Path,
    raw: dict[str, object],
) -> None:
    pid = str(raw.get("id") or "")
    if not _VALID_ID_RE.match(pid):
        raise ValueError(f"{manifest_path}: invalid id {pid!r}")
    if pid != plugin_dir.name:
        raise ValueError(f"{manifest_path}: directory '{plugin_dir.name}' must match manifest id '{pid}'")
    kind = str(raw.get("kind") or "")
    if kind != expected_kind:
        raise ValueError(f"{manifest_path}: expected kind={expected_kind!r}, got {kind!r}")
    fmt = str(raw.get("format") or "python")
    if fmt not in ("python", "json"):
        raise ValueError(f"{manifest_path}: unsupported format {fmt!r}")
    for required in ("name", "version", "apiVersion"):
        if not raw.get(required):
            raise ValueError(f"{manifest_path}: missing required field '{required}'")
    api_ver = int(raw["apiVersion"])  # type: ignore[arg-type]
    if api_ver < 1:
        raise ValueError(f"{manifest_path}: invalid apiVersion {api_ver}")

    entry = str(raw.get("entry") or "")
    if not entry:
        entry = "recipe.json" if fmt == "json" else ("extractor.py" if kind == "extractor" else "source.py")
    entry_path = (plugin_dir / entry).resolve()
    if not str(entry_path).startswith(str(plugin_dir.resolve())) or not entry_path.is_file():
        raise ValueError(f"{manifest_path}: missing entry file '{entry}'")

    if fmt == "python":
        ast.parse(entry_path.read_text(encoding="utf-8"), filename=str(entry_path))
    else:
        parsed_recipe = json.loads(entry_path.read_text(encoding="utf-8"))
        if not isinstance(parsed_recipe, dict):
            raise ValueError(f"{entry_path}: JSON recipe must be an object")


def _cmd_validate(catalog_dir: Path) -> int:
    count = 0
    for section_name, expected_kind, plugin_dir, manifest_path, raw in _iter_plugins(catalog_dir):
        _validate_manifest(section_name, expected_kind, plugin_dir, manifest_path, raw)
        count += 1
    if count == 0:
        print(f"ERROR: No plugins found under {catalog_dir}", file=sys.stderr)
        return 1
    print(f"Validated {count} plugin(s) cleanly.")
    return 0


def _zip_plugin_dir(plugin_dir: Path, dest_zip: Path, clean_manifest: dict[str, object]) -> bytes:
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    files = sorted(
        (
            p
            for p in plugin_dir.rglob("*")
            if p.is_file()
            and "__pycache__" not in p.parts
            and p.suffix != ".pyc"
            and not p.name.startswith(".")
        ),
        key=lambda p: p.relative_to(plugin_dir).as_posix(),
    )
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fpath in files:
            rel = fpath.relative_to(plugin_dir).as_posix()
            zinfo = zipfile.ZipInfo(rel, date_time=_FIXED_ZIP_DATE)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.external_attr = 0o644 << 16
            if rel == "manifest.json":
                data = (json.dumps(clean_manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            else:
                data = fpath.read_bytes()
            zf.writestr(zinfo, data)
    return dest_zip.read_bytes()


def _cmd_build(catalog_dir: Path, out_dir: Path, base_url: str, sign_key_path: Path | None) -> int:
    if _cmd_validate(catalog_dir) != 0:
        return 1

    priv_pem: bytes | None = None
    if sign_key_path is not None:
        priv_pem = sign_key_path.read_bytes()
    else:
        env_key = os.getenv("ANIMELAB_REPO_SIGNING_KEY", "").strip()
        if env_key:
            priv_pem = (env_key.replace("\\n", "\n").rstrip() + "\n").encode("utf-8")

    priv_key = _load_private_key(priv_pem) if priv_pem else None
    pub_pem_str = ""
    if priv_key is not None:
        from cryptography.hazmat.primitives import serialization

        pub_pem_str = (
            priv_key.public_key()
            .public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("utf-8")
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    clean_base = base_url.rstrip("/")
    entries: list[dict[str, object]] = []

    for section_name, expected_kind, plugin_dir, _manifest_path, raw in _iter_plugins(catalog_dir):
        clean_manifest = _canonical_clean_manifest(raw)
        pid = str(clean_manifest["id"])
        version = str(clean_manifest["version"])
        rel_pkg = f"packages/{section_name}/{pid}-{version}.zip"
        pkg_bytes = _zip_plugin_dir(plugin_dir, out_dir / rel_pkg, clean_manifest)
        digest = hashlib.sha256(pkg_bytes).hexdigest()
        signature = _sign_hex_digest(digest, priv_key) if priv_key is not None else ""
        dl_url = f"{clean_base}/{rel_pkg}" if clean_base else rel_pkg

        entry_obj: dict[str, object] = {
            "id": pid,
            "name": clean_manifest.get("name", pid),
            "version": version,
            "apiVersion": int(clean_manifest["apiVersion"]),  # type: ignore[arg-type]
            "kind": expected_kind,
            "format": clean_manifest.get("format", "python"),
            "lang": clean_manifest.get("lang", "fr"),
            "baseUrl": clean_manifest.get("baseUrl", ""),
            "domains": list(clean_manifest.get("domains") or []),  # type: ignore[call-overload]
            "description": clean_manifest.get("description", ""),
            "author": clean_manifest.get("author", "AnimeLab"),
            "sha256": digest,
            "signature": signature,
            "downloadUrl": dl_url,
        }
        for optional_key in (
            "iconUrl",
            "proxyImages",
            "mediaDomains",
            "supportedVoices",
            "supportedServers",
            "supportedQualities",
            "supportsCustomBaseUrl",
            "capabilities",
        ):
            if optional_key in clean_manifest:
                entry_obj[optional_key] = clean_manifest[optional_key]
        entries.append(entry_obj)

    index_payload: dict[str, object] = {
        "schemaVersion": 1,
        "sdkApiVersion": 1,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "plugins": entries,
    }
    if pub_pem_str:
        index_payload["publicKeyPem"] = pub_pem_str
        (out_dir / "public_key.pem").write_text(pub_pem_str, encoding="utf-8")

    (out_dir / "index.json").write_text(
        json.dumps(index_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    min_text = json.dumps(index_payload, separators=(",", ":"), ensure_ascii=False)
    min_path = out_dir / "index.min.json"
    min_path.write_text(min_text, encoding="utf-8")

    if priv_key is not None:
        min_sha = hashlib.sha256(min_text.encode("utf-8")).hexdigest()
        (out_dir / "index.min.json.sig").write_text(
            _sign_hex_digest(min_sha, priv_key) + "\n", encoding="utf-8"
        )

    print(f"Built {len(entries)} signed plugin package(s) into {out_dir}")
    return 0


def _cmd_verify(dist_dir: Path, public_key_path: Path) -> int:
    pub_key = _load_public_key(public_key_path.read_bytes())
    min_path = dist_dir / "index.min.json"
    sig_path = dist_dir / "index.min.json.sig"
    if not min_path.is_file() or not sig_path.is_file():
        print("ERROR: Missing index.min.json or index.min.json.sig", file=sys.stderr)
        return 1

    min_sha = hashlib.sha256(min_path.read_bytes()).hexdigest()
    sig_b64 = sig_path.read_text(encoding="utf-8").strip()
    if not _verify_hex_digest(min_sha, sig_b64, pub_key):
        print("ERROR: index.min.json.sig failed Ed25519 verification", file=sys.stderr)
        return 1

    payload = json.loads(min_path.read_text(encoding="utf-8"))
    plugins = payload.get("plugins") or []
    for entry in plugins:
        sub = "sources" if entry["kind"] == "source" else "extractors"
        zip_path = dist_dir / "packages" / sub / f"{entry['id']}-{entry['version']}.zip"
        if not zip_path.is_file():
            print(f"ERROR: Missing archive {zip_path}", file=sys.stderr)
            return 1
        actual_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
        if actual_sha != entry["sha256"]:
            print(f"ERROR: SHA-256 mismatch for {entry['id']}", file=sys.stderr)
            return 1
        if not _verify_hex_digest(actual_sha, entry["signature"], pub_key):
            print(f"ERROR: Signature mismatch for {entry['id']}", file=sys.stderr)
            return 1

    print(f"Verified index.min.json.sig and {len(plugins)} package signature(s) successfully.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate, build, and verify animelab-sources repository")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate all plugin manifests and entrypoints")
    p_val.add_argument("--catalog", type=Path, default=Path("."))

    p_build = sub.add_parser("build", help="Package ZIPs and write signed index files")
    p_build.add_argument("--catalog", type=Path, default=Path("."))
    p_build.add_argument("--out", type=Path, required=True)
    p_build.add_argument("--base-url", default="")
    p_build.add_argument("--sign-key", type=Path, default=None)

    p_ver = sub.add_parser("verify", help="Verify index.min.json.sig and all ZIP signatures")
    p_ver.add_argument("--dist", type=Path, required=True)
    p_ver.add_argument("--public-key", type=Path, default=Path("public_key.pem"))

    args = parser.parse_args(argv)
    if args.command == "validate":
        return _cmd_validate(args.catalog)
    if args.command == "build":
        return _cmd_build(args.catalog, args.out, args.base_url, args.sign_key)
    if args.command == "verify":
        return _cmd_verify(args.dist, args.public_key)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
