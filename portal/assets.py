"""Allowlisted static assets with versioned URLs and precompressed bytes."""
from functools import lru_cache
import gzip
from hashlib import sha256
import re

from django.conf import settings
from fastapi import HTTPException, Request
from fastapi.responses import Response

from .views import ASSETS


@lru_cache(maxsize=24)
def asset(name, *, returning=False):
    if name not in ASSETS:
        raise HTTPException(404)
    path, mime = ASSETS[name]
    if not path.is_file():
        raise HTTPException(404)
    data = path.read_bytes()
    if name == "index.html":
        # Presence of a cookie is only a display hint. It conveys no authority
        # and needs no database call when painting the first screen.
        if returning:
            data = data.replace(b"<body data-guest>", b"<body>", 1)

        def version(match):
            key = match.group(1).decode()
            return match.group(0) + b"?v=" + asset(key)[3].encode()
        # Fingerprint individual URLs in responsive image lists as well as href/src.
        data = re.sub(rb"/assets/([A-Za-z0-9_.-]+)(?=[\"']|\s+\d+w[,\"'])", version, data)
    version_id = sha256(data).hexdigest()[:16]
    compressed = data if mime == "image/webp" else gzip.compress(data, compresslevel=6, mtime=0)
    return data, compressed, mime, version_id


async def serve(request: Request, name: str):
    returning = name == "index.html" and settings.SESSION_COOKIE_NAME in request.cookies
    raw, compressed, mime, version = asset(name, returning=True) if returning else asset(name)
    encoded = {p.split(";")[0].strip() for p in request.headers.get("accept-encoding", "").lower().split(",")
               if not re.search(r";\s*q=0(?:\.0*)?\s*$", p)}
    zipped = "gzip" in encoded and len(compressed) < len(raw)
    headers = {"Cache-Control": "private, no-store"}
    if name != "index.html":
        fingerprint = request.query_params.get("v") == version
        headers.update({
            "Cache-Control": "public, max-age=31536000, immutable" if fingerprint else "public, no-cache",
            "ETag": f'"{version}{"-gz" if zipped else ""}"',
        })
    headers["Vary"] = "Accept-Encoding, Cookie" if name == "index.html" else "Accept-Encoding"
    if zipped:
        headers["Content-Encoding"] = "gzip"
    if "ETag" in headers and headers["ETag"] == request.headers.get("if-none-match"):
        return Response(status_code=304, headers=headers)
    data = compressed if zipped else raw
    headers["Content-Length"] = str(len(data))
    return Response(data if request.method != "HEAD" else b"", media_type=mime, headers=headers)


async def index(request: Request):
    return await serve(request, "index.html")
