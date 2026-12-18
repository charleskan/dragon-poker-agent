"""Split a tested BuildKit OCI layout and publish its original manifest to Drapo.

prepare LAYOUT OUT writes OUT/{small,large}. Restore small and optionally large
under OUT for verify OUT (offline) and publish OUT. Pass TESTED_IMAGE_ID throughout
and prepare's manifest_digest as MANIFEST_DIGEST across jobs.
"""
import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit

import release

HOST = "asia-northeast1-docker.pkg.dev"
REPO = f"/v2/{release.PROJECT}/drapo/app"
UPLOADS = REPO + "/blobs/uploads/"
INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
TAR = "application/vnd.oci.image.layer.v1.tar"
SHA256 = re.compile("sha256:[0-9a-f]{64}")
MIB = 1024 * 1024


@dataclass(frozen=True)
class Blob:
    digest: str
    size: int
    path: Optional[Path]  # None only for omitted large layers
    large: bool


def sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def file_digest(stream):
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(MIB), b""):
        h.update(block)
    return "sha256:" + h.hexdigest()


def parse(raw):
    def unique_keys(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return obj
    return json.loads(raw, object_pairs_hook=unique_keys)


def check_file(path, size=None):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or unsafe OCI file")
    length = path.stat().st_size
    if (size is None and length > 4 * MIB) or (size is not None and length != size):
        raise ValueError("Invalid OCI file size")


def descriptor(desc, types, small, large=None):
    digest, size = desc["digest"], desc["size"]
    if (not SHA256.fullmatch(digest) or type(size) is not int or size <= 0 or
            desc["mediaType"] not in types or "urls" in desc or "data" in desc):
        raise ValueError("Invalid OCI descriptor")
    big = desc["mediaType"].startswith(TAR) and size >= MIB
    base = large if big else small
    path = base / "blobs/sha256" / digest[7:] if base else None
    return Blob(digest, size, path, big)


def metadata(path, blob=None):
    check_file(path)
    raw = path.read_bytes()
    if blob and (len(raw) != blob.size or sha256(raw) != blob.digest):
        raise ValueError("OCI metadata integrity failure")
    return raw


def platform(info):
    if info["os"] != "linux" or info["architecture"] != "amd64":
        raise ValueError("Expected linux/amd64")


def read_manifest(small, pin):
    index = parse(metadata(small / "index.json"))
    if (parse(metadata(small / "oci-layout"))["imageLayoutVersion"] != "1.0.0" or
            index["schemaVersion"] != 2 or index.get("mediaType", INDEX) != INDEX or
            not isinstance(index["manifests"], list) or len(index["manifests"]) != 1):
        raise ValueError("Expected a single OCI image")
    entry = index["manifests"][0]
    if "platform" in entry:
        platform(entry["platform"])
    blob = descriptor(entry, (MANIFEST,), small)
    if pin is not None and entry["digest"] != pin:
        raise ValueError("Manifest differs from prepared image")
    return metadata(blob.path, blob)


def check_layer(blob, media, diff):
    check_file(blob.path, blob.size)
    with blob.path.open("rb") as stream:
        if file_digest(stream) != blob.digest:
            raise ValueError("Layer integrity failure")
    # The Docker ID binds uncompressed layers in order. A pinned manifest
    # binds the compressed digests too, so only decompress once at prepare.
    if diff:
        actual = blob.digest
        if media == TAR + "+gzip":
            with gzip.open(blob.path) as stream:
                actual = file_digest(stream)
        if actual != diff:
            raise ValueError("Layer differs from tested root filesystem")


def load_image(small, large, tested, pin=None):
    for root in (small, large):
        if root and any(p.is_symlink() for p in (root, root / "blobs", root / "blobs/sha256")):
            raise ValueError("Unsafe OCI directory")
    raw = read_manifest(small, pin)
    manifest = parse(raw)
    if (manifest["schemaVersion"] != 2 or manifest["mediaType"] != MANIFEST or
            "subject" in manifest or "artifactType" in manifest or not isinstance(manifest["layers"], list)):
        raise ValueError("Invalid OCI image manifest")
    config = descriptor(manifest["config"], (CONFIG,), small)
    if config.digest != tested:
        raise ValueError("Config does not match TESTED_IMAGE_ID")
    image = parse(metadata(config.path, config))
    platform(image)
    rootfs = image["rootfs"]
    diffs = rootfs["diff_ids"]
    if rootfs["type"] != "layers" or not isinstance(diffs, list) or len(diffs) != len(manifest["layers"]):
        raise ValueError("Invalid root filesystem")

    blobs = {config.digest: config}
    for desc, diff in zip(manifest["layers"], diffs):
        blob = descriptor(desc, (TAR, TAR + "+gzip"), small, large)
        if not SHA256.fullmatch(diff) or blobs.setdefault(blob.digest, blob) != blob:
            raise ValueError("Invalid layer reference")
        if blob.path is not None:
            check_layer(blob, desc["mediaType"], diff if pin is None else None)
    return raw, list(blobs.values())


def large_key(blobs):
    digests = sorted({b.digest for b in blobs if b.large})
    return hashlib.sha256("\n".join(digests).encode()).hexdigest()


def report(line, destination="GITHUB_STEP_SUMMARY"):
    print(line)
    if os.environ.get(destination):
        with open(os.environ[destination], "a", encoding="utf-8") as out:
            print(line, file=out)


def prepare(layout, out, tested):
    raw, blobs = load_image(layout, layout, tested)
    small, large = out / "small", out / "large"
    if out.is_symlink():
        raise ValueError("Unsafe output directory")
    for root in (small, large):
        root.mkdir(parents=True)
        (root / "blobs/sha256").mkdir(parents=True)
    for name in ("oci-layout", "index.json", "blobs/sha256/" + sha256(raw)[7:]):
        shutil.copyfile(layout / name, small / name)
    for blob in blobs:
        dest = large if blob.large else small
        shutil.copyfile(blob.path, dest / "blobs/sha256" / blob.path.name)
    big = [b for b in blobs if b.large]
    report(f"OCI 映像共 {len(blobs)} 個 blob，其中 {len(big)} 個大型圖層共 {sum(b.size for b in big):,} bytes。")
    return dict(large_key=large_key(blobs), large_count=len(big), manifest_digest=sha256(raw))


def upload_path(location, digest):
    # Keep the opaque upload session and its original query, but never follow
    # redirects or send credentials to a server selected by a Location header.
    url = urlsplit(location)
    if ((url.scheme, url.netloc) not in (("", ""), ("https", HOST)) or
            not url.path.startswith(UPLOADS) or url.fragment or
            ".." in unquote(url.path).split("/") or "\\" in unquote(url.path) or
            "digest" in parse_qs(url.query, keep_blank_values=True)):
        raise ValueError("Unsafe registry upload location")
    return url.path + ("?" + url.query + "&" if url.query else "?") + "digest=" + digest


class Registry:
    def __init__(self, token):
        self.token = token

    def request(self, method, path, expected, body=None, headers=None):
        fields = {"Authorization": "Bearer " + self.token, **(headers or {})}
        with closing(HTTPSConnection(HOST, timeout=180, blocksize=MIB)) as connection:
            connection.request(method, path, body, fields)
            with connection.getresponse() as response:
                if response.status not in expected:
                    raise ValueError(f"Registry {method} failed (HTTP {response.status})")
                return response.status, response.headers

    def missing(self, blob):
        status, headers = self.request("HEAD", REPO + "/blobs/" + blob.digest, (200, 404))
        if status == 404:
            return True
        if (headers.get("Docker-Content-Digest", blob.digest) != blob.digest or
                headers.get("Content-Length") != str(blob.size)):
            raise ValueError("Unexpected registry blob")
        return False

    def upload(self, blob):
        _, headers = self.request("POST", UPLOADS, (202,), b"")
        path = upload_path(headers.get("Location", ""), blob.digest)
        # Artifact Registry requires a monolithic upload with a known length.
        fields = {"Content-Type": "application/octet-stream", "Content-Length": str(blob.size)}
        with blob.path.open("rb") as stream:
            _, headers = self.request("PUT", path, (201,), stream, fields)
        if headers.get("Docker-Content-Digest", blob.digest) != blob.digest:
            raise ValueError("Uploaded digest mismatch")


def publish(raw, blobs, sha, token):
    if not token or not token.isascii() or not token.isprintable():
        raise ValueError("Invalid credential")
    wanted = sha256(raw)
    try:
        digest = release.digest(sha, token)
    except HTTPError as exc:
        if exc.code != 404:
            raise
    else:
        report(f"沿用已核對的提交標籤 `{digest}`，無需上傳。")
        return dict(digest=digest, confirmed=digest == wanted)

    registry = Registry(token)
    with ThreadPoolExecutor(max_workers=4) as pool:
        missing = [b for b, absent in zip(blobs, pool.map(registry.missing, blobs)) if absent]
        if any(b.path is None for b in missing):
            raise ValueError("Large layer absent in Artifact Registry. Rerun manually with all layers.")
        list(pool.map(registry.upload, missing))

    # The repository enforces immutable tags, including concurrent pushes.
    _, headers = registry.request("PUT", REPO + "/manifests/" + sha, (201,), raw, {"Content-Type": MANIFEST})
    digest = release.digest(sha, token)
    if digest != wanted or headers.get("Docker-Content-Digest", wanted) != wanted:
        raise ValueError("Published tag differs from tested manifest")
    report(f"已核對映像 `{digest}`。上傳 {len(missing)}/{len(blobs)} 個 blob "
           f"({sum(b.size for b in missing):,}/{sum(b.size for b in blobs):,} bytes)。")
    return dict(digest=digest, confirmed=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("prepare", "verify", "publish"):
        command = commands.add_parser(action)
        if action == "prepare":
            command.add_argument("layout", type=Path)
        command.add_argument("out", type=Path)
    args = parser.parse_args()
    tested = os.environ["TESTED_IMAGE_ID"]
    if args.command == "prepare":
        outputs = prepare(args.layout, args.out, tested)
    else:
        large = args.out / "large"
        if args.out.is_symlink() or large.is_symlink():
            raise ValueError("Unsafe artifact directory")
        raw, blobs = load_image(args.out / "small", large if large.exists() else None,
                                tested, os.environ["MANIFEST_DIGEST"])
        if "LAYER_KEY" in os.environ and os.environ["LAYER_KEY"] != large_key(blobs):
            raise ValueError("Unexpected layer receipt key")
        if args.command == "verify":
            print(f"Verified {sha256(raw)} with {sum(b.path is not None for b in blobs)}/{len(blobs)} blobs")
            return
        if os.environ["PROJECT_NUMBER"] != release.NUMBER:
            raise ValueError("Unexpected project")
        outputs = publish(raw, blobs, os.environ["GITHUB_SHA"], os.environ["STATE_TOKEN"])
    for key, value in outputs.items():
        report(f"{key}={str(value).lower()}", "GITHUB_OUTPUT")


if __name__ == "__main__":
    try:
        main()
    except HTTPError as exc:
        sys.exit(f"Tag lookup failed (HTTP {exc.code})")
    except (ValueError, KeyError, TypeError, OSError, EOFError, zlib.error, HTTPException) as exc:
        sys.exit(f"Image delivery failed: {exc}")
