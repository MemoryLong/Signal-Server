#!/usr/bin/env python3
"""Local TUS server for Signal attachments.

Implements the subset of the official signalapp/tus-server used for attachment
uploads: Signal HS256 JWT auth, Upload-Metadata filename, optional SHA-256
checksum, creation, creation-with-upload, deferred upload length, HEAD/PATCH
resume, expiration, and final storage into the local Silo S3 bucket.
"""

import asyncio
import base64
import datetime
import email.utils
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
import urllib.parse

import aiohttp
from aiohttp import web

TUS_VERSION = "1.0.0"
EXPIRATION_SECONDS = 7 * 24 * 60 * 60
MAX_TOKEN_AGE_SECONDS = 7 * 24 * 60 * 60
CHECKSUM_HEADER = "x-signal-checksum-sha256"

DB_PATH = os.environ.get("TUS_DB_PATH", "/data/tus.db")
UPLOAD_DIR = os.environ.get("TUS_UPLOAD_DIR", "/data/uploads")
AUTH_SECRET_B64 = os.environ.get("TUS_AUTH_SECRET", "")
PUBLIC_BASE_URL = os.environ.get("TUS_PUBLIC_BASE_URL", "https://signal.memorylong.com").rstrip("/")
SILO_ENDPOINT = os.environ.get("SILO_ENDPOINT", "http://silo:9000").rstrip("/")
SILO_BUCKET = os.environ.get("SILO_BUCKET", "signal-cdn")
SILO_REGION = os.environ.get("AWS_REGION", "us-east-1")
SILO_ACCESS_KEY = os.environ.get("S3_ACCESS_KEY", "local")
SILO_SECRET_KEY = os.environ.get("S3_SECRET_KEY", "local")
LISTEN_HOST = os.environ.get("TUS_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("TUS_LISTEN_PORT", "1080"))

KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("tusd")


class ApiError(Exception):
    def __init__(self, status, message=""):
        super().__init__(message)
        self.status = status
        self.message = message


def error_response(status, message=""):
    if message:
        return web.json_response({"status": status, "error": message}, status=status)
    return web.Response(status=status)


def b64url_decode(segment):
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _invalid_credentials():
    return ApiError(401, "invalid credentials")


def authenticate_request(request):
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        raise ApiError(401, "missing credentials")
    if not auth_header.startswith("Bearer "):
        raise ApiError(400, "invalid auth format")
    token = auth_header[len("Bearer "):]
    parts = token.split(".")
    if len(parts) != 3:
        raise _invalid_credentials()
    try:
        header = json.loads(b64url_decode(parts[0]))
        payload = json.loads(b64url_decode(parts[1]))
        signature = b64url_decode(parts[2])
    except Exception:
        raise _invalid_credentials()
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise _invalid_credentials()
    if not AUTH_SECRET_B64:
        raise ApiError(500, "server auth secret is not configured")
    try:
        secret = base64.b64decode(AUTH_SECRET_B64)
    except Exception:
        raise ApiError(500, "invalid server auth secret")
    signing_input = (parts[0] + "." + parts[1]).encode("ascii")
    expected = hmac.new(secret, signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        raise _invalid_credentials()
    if not isinstance(payload, dict):
        raise _invalid_credentials()
    now = time.time()
    iat = payload.get("iat")
    if isinstance(iat, bool) or not isinstance(iat, (int, float)) or now - iat > MAX_TOKEN_AGE_SECONDS:
        raise _invalid_credentials()
    exp = payload.get("exp")
    if exp is not None and (isinstance(exp, bool) or not isinstance(exp, (int, float)) or now >= exp):
        raise _invalid_credentials()
    nbf = payload.get("nbf")
    if nbf is not None and (isinstance(nbf, bool) or not isinstance(nbf, (int, float)) or now < nbf):
        raise _invalid_credentials()
    aud = payload.get("aud")
    if isinstance(aud, list):
        audience_ok = "attachments" in aud
    else:
        audience_ok = aud == "attachments"
    if not audience_ok:
        raise _invalid_credentials()
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub:
        raise _invalid_credentials()
    scope = payload.get("scope")
    if scope is not None and scope not in ("read", "write"):
        raise _invalid_credentials()
    max_len = payload.get("maxLen")
    if isinstance(max_len, bool) or not isinstance(max_len, (int, float)):
        raise _invalid_credentials()
    if int(max_len) != max_len or max_len < 0:
        raise _invalid_credentials()
    return {"subject": sub, "max_len": int(max_len)}


def parse_upload_metadata(headers):
    raw = headers.get("Upload-Metadata")
    if raw is None:
        return {}
    metadata = {}
    for pair in raw.split(","):
        pieces = pair.split(" ", 1)
        key = pieces[0]
        if not key:
            raise ApiError(400, "upload-metadata entries must have keys")
        if len(pieces) < 2:
            continue
        value_b64 = pieces[1]
        try:
            value_bytes = base64.b64decode(value_b64, validate=False)
        except Exception:
            raise ApiError(400, "upload metadata must be base64 encoded")
        if key == "filename":
            metadata["filename"] = value_bytes.decode("utf-8", errors="replace")
    return metadata


def parse_checksum(headers):
    raw = headers.get(CHECKSUM_HEADER)
    if raw is None:
        return None
    try:
        value = base64.b64decode(raw, validate=True)
    except Exception:
        raise ApiError(400, "checksum should be base64")
    if len(value) != 32:
        raise ApiError(400, "SHA-256 checksum should be 32 bytes")
    return raw


def parse_int_header(headers, name):
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def format_expires(expires_at):
    return email.utils.formatdate(expires_at, usegmt=True)


def upload_response_headers(offset, expires_at, upload_length=None):
    headers = {
        "Upload-Offset": str(offset),
        "Upload-Expires": format_expires(expires_at),
        "Cache-Control": "no-store",
        "Tus-Resumable": TUS_VERSION,
    }
    if upload_length is not None:
        headers["Upload-Length"] = str(upload_length)
    return headers


def public_upload_location(key):
    return f"{PUBLIC_BASE_URL}/tus/attachments/{urllib.parse.quote(key, safe='')}"


def _sign(key, message):
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _s3_signing_key(datestamp):
    date_key = _sign(("AWS4" + SILO_SECRET_KEY).encode("utf-8"), datestamp)
    region_key = _sign(date_key, SILO_REGION)
    service_key = _sign(region_key, "s3")
    return _sign(service_key, "aws4_request")


def s3_request_headers(method, key, payload_hash, extra_headers=None):
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    parsed = urllib.parse.urlsplit(SILO_ENDPOINT)
    host = parsed.netloc
    canonical_uri = "/" + urllib.parse.quote(SILO_BUCKET, safe="-_.~") + "/" + urllib.parse.quote(key, safe="-_.~")
    headers = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if extra_headers:
        for name, value in extra_headers.items():
            headers[name.lower()] = value
    header_names = sorted(headers)
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in header_names)
    signed_headers = ";".join(header_names)
    canonical_request = "\n".join(
        [
            method,
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    scope = f"{datestamp}/{SILO_REGION}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signature = hmac.new(_s3_signing_key(datestamp), string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={SILO_ACCESS_KEY}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    # Preserve Host spelling for aiohttp.
    headers["Host"] = headers.pop("host")
    return headers


class TusStore:
    def __init__(self, db_path, upload_dir):
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        os.makedirs(upload_dir, exist_ok=True)
        self.upload_dir = upload_dir
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS uploads (
                key TEXT PRIMARY KEY,
                upload_length INTEGER,
                checksum TEXT,
                offset INTEGER NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        self.conn.commit()

    def temp_path(self, key):
        return os.path.join(self.upload_dir, hashlib.sha256(key.encode("utf-8")).hexdigest() + ".part")

    def _row(self, key):
        cur = self.conn.execute(
            "SELECT upload_length, checksum, offset, expires_at FROM uploads WHERE key = ?",
            (key,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return {
            "upload_length": row[0],
            "checksum": row[1],
            "offset": row[2],
            "expires_at": row[3],
        }

    def _delete_row(self, key):
        self.conn.execute("DELETE FROM uploads WHERE key = ?", (key,))
        self.conn.commit()

    def cleanup_unlocked(self, key):
        self._delete_row(key)
        try:
            os.remove(self.temp_path(key))
        except FileNotFoundError:
            pass

    def cleanup_expired(self):
        now = time.time()
        cur = self.conn.execute("SELECT key FROM uploads WHERE expires_at <= ?", (now,))
        expired = [row[0] for row in cur.fetchall()]
        for key in expired:
            self.cleanup_unlocked(key)
        return len(expired)


async def s3_head(session, key):
    headers = s3_request_headers("HEAD", key, hashlib.sha256(b"").hexdigest())
    url = f"{SILO_ENDPOINT}/{urllib.parse.quote(SILO_BUCKET, safe='-_.~')}/{urllib.parse.quote(key, safe='-_.~')}"
    async with session.head(url, headers=headers) as response:
        if response.status == 404:
            return None
        if response.status == 200:
            length = response.headers.get("Content-Length")
            return int(length) if length is not None else None
        raise RuntimeError(f"Silo HEAD {key} failed: HTTP {response.status}")


async def s3_put(session, key, path, checksum_b64):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    payload_hash = digest.hexdigest()
    extra = {"content-type": "application/octet-stream"}
    if checksum_b64:
        extra["x-amz-meta-x-signal-checksum-sha256"] = checksum_b64
    headers = s3_request_headers("PUT", key, payload_hash, extra)
    headers["Content-Length"] = str(size)
    url = f"{SILO_ENDPOINT}/{urllib.parse.quote(SILO_BUCKET, safe='-_.~')}/{urllib.parse.quote(key, safe='-_.~')}"
    with open(path, "rb") as handle:
        async with session.put(url, data=handle, headers=headers) as response:
            body = await response.read()
            if response.status not in (200, 201, 204):
                raise RuntimeError(f"Silo PUT {key} failed: HTTP {response.status} {body[:300]!r}")


class TusService:
    def __init__(self, store, session):
        self.store = store
        self.session = session
        self.locks = [asyncio.Lock() for _ in range(64)]

    def key_lock(self, key):
        return self.locks[hash(key) % len(self.locks)]

    def verify_expired(self, key):
        row = self.store._row(key)
        if row is None:
            return None
        if row["expires_at"] <= time.time():
            self.store.cleanup_unlocked(key)
            return None
        return row

    async def append_body(self, key, request, row, max_len):
        upload_length = row["upload_length"]
        if upload_length is not None and upload_length > max_len:
            self.store.cleanup_unlocked(key)
            raise ApiError(413, "Upload-Length exceeds maximum upload size")
        path = self.store.temp_path(key)
        offset = row["offset"]
        if offset == 0:
            handle = open(path, "wb")
        else:
            if not os.path.exists(path):
                raise ApiError(500, "upload staging file missing")
            handle = open(path, "r+b")
            handle.seek(offset)
            handle.truncate()
        try:
            offset = await self._read_body_into(request, key, handle, offset, upload_length, max_len)
        finally:
            handle.close()
        if upload_length is not None and offset == upload_length:
            await self.finalize(key, row["checksum"])
        else:
            self.store.conn.execute("UPDATE uploads SET offset = ? WHERE key = ?", (offset, key))
            self.store.conn.commit()
            row["offset"] = offset
        return offset

    async def _read_body_into(self, request, key, handle, offset, upload_length, max_len):
        async for chunk in request.content.iter_chunked(256 * 1024):
            if not chunk:
                continue
            new_offset = offset + len(chunk)
            if upload_length is not None and new_offset > upload_length:
                self.store.cleanup_unlocked(key)
                raise ApiError(413, "body exceeds Upload-Length")
            if new_offset > max_len:
                self.store.cleanup_unlocked(key)
                raise ApiError(413, "body exceeds maximum upload size")
            handle.write(chunk)
            offset = new_offset
        handle.flush()
        return offset

    async def finalize(self, key, checksum_b64):
        path = self.store.temp_path(key)
        if not os.path.exists(path):
            self.store.cleanup_unlocked(key)
            raise ApiError(500, "upload staging file missing")
        if checksum_b64:
            expected = base64.b64decode(checksum_b64)
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
            actual = digest.digest()
            if not hmac.compare_digest(actual, expected):
                self.store.cleanup_unlocked(key)
                raise ApiError(415, "The SHA-256 checksum you specified did not match what we received")
        try:
            await s3_put(self.session, key, path, checksum_b64)
        except Exception as exc:
            logger.exception("failed to store completed upload key=%s: %s", key, exc)
            raise ApiError(502, "object store upload failed")
        self.store.cleanup_unlocked(key)
        logger.info("upload complete key=%s", key)

    async def create(self, request, claims):
        metadata = parse_upload_metadata(request.headers)
        checksum = parse_checksum(request.headers)
        key = metadata.get("filename")
        if key is None:
            raise ApiError(400, "bad filename metadata")
        self._authorize_key(claims, key, "invalid filename metadata")
        max_len = claims["max_len"]

        content_type = request.headers.get("Content-Type")
        content_length = parse_int_header(request.headers, "Content-Length")
        chunked = request.headers.get("Transfer-Encoding", "").lower() == "chunked"
        has_body = (content_length is not None and content_length > 0) or chunked
        if has_body and content_type != "application/offset+octet-stream":
            raise ApiError(415, "body requires application/offset+octet-stream content-type")

        upload_length_raw = request.headers.get("Upload-Length")
        defer_raw = request.headers.get("Upload-Defer-Length")
        upload_length = parse_int_header(request.headers, "Upload-Length")
        defer_length = parse_int_header(request.headers, "Upload-Defer-Length")
        if upload_length_raw is None and defer_raw is None:
            raise ApiError(400, "must contain Upload-Length or Upload-Defer-Length header")
        if upload_length_raw is not None and upload_length is None:
            raise ApiError(400, "bad Upload-Length header")
        if defer_raw is not None and defer_length != 1:
            raise ApiError(400, "bad Upload-Defer-Length")
        if upload_length is not None and upload_length < 0:
            raise ApiError(400, "bad Upload-Length header")

        async with self.key_lock(key):
            existing = self.verify_expired(key)
            if existing is not None and existing["offset"] > 0:
                logger.info("duplicate object creation key=%s", key)
                self.store.cleanup_unlocked(key)
                raise ApiError(409, "object already exists")
            if upload_length is not None and upload_length > max_len:
                self.store.cleanup_unlocked(key)
                raise ApiError(413, "Upload-Length exceeds maximum upload size")

            expires_at = time.time() + EXPIRATION_SECONDS
            if existing is not None:
                self.store.cleanup_unlocked(key)
            with open(self.store.temp_path(key), "wb"):
                pass
            self.store.conn.execute(
                "INSERT INTO uploads (key, upload_length, checksum, offset, expires_at) VALUES (?, ?, ?, 0, ?)",
                (key, upload_length, checksum, expires_at),
            )
            self.store.conn.commit()
            row = {
                "upload_length": upload_length,
                "checksum": checksum,
                "offset": 0,
                "expires_at": expires_at,
            }
            offset = 0
            if has_body:
                offset = await self.append_body(key, request, row, max_len)
            return web.Response(
                status=201,
                headers={
                    "Location": public_upload_location(key),
                    "Upload-Expires": format_expires(expires_at),
                    "Upload-Offset": str(offset),
                    "Tus-Resumable": TUS_VERSION,
                },
            )

    def _authorize_key(self, claims, key, invalid_message="invalid key"):
        if claims["subject"] != key:
            raise ApiError(401)
        if not KEY_RE.match(key):
            raise ApiError(400, invalid_message)
        return claims

    def _authorize_path(self, request, key):
        return self._authorize_key(authenticate_request(request), key)

    async def head(self, request, key):
        claims = self._authorize_path(request, key)
        max_len = claims["max_len"]
        async with self.key_lock(key):
            row = self.verify_expired(key)
            if row is not None:
                return web.Response(
                    status=200,
                    headers=upload_response_headers(row["offset"], row["expires_at"], row["upload_length"]),
                )
        try:
            size = await s3_head(self.session, key)
        except Exception as exc:
            logger.exception("head fallback failed key=%s: %s", key, exc)
            raise ApiError(502, "object store head failed")
        if size is None:
            raise ApiError(404)
        return web.Response(
            status=200,
            headers=upload_response_headers(size, time.time(), size),
        )

    async def patch(self, request, key):
        claims = self._authorize_path(request, key)
        max_len = claims["max_len"]
        async with self.key_lock(key):
            row = self.verify_expired(key)
            if row is None:
                raise ApiError(404)
            header_offset = parse_int_header(request.headers, "Upload-Offset")
            if header_offset is None or header_offset != row["offset"]:
                raise ApiError(409, "incorrect upload offset")
            header_length = parse_int_header(request.headers, "Upload-Length")
            if row["upload_length"] is not None and header_length is not None and row["upload_length"] != header_length:
                raise ApiError(400, "upload length cannot change")
            if row["upload_length"] is None and header_length is not None:
                if header_length < 0:
                    raise ApiError(400, "bad Upload-Length header")
                row["upload_length"] = header_length
                self.store.conn.execute("UPDATE uploads SET upload_length = ? WHERE key = ?", (header_length, key))
                self.store.conn.commit()
            offset = await self.append_body(key, request, row, max_len)
            return web.Response(
                status=204,
                headers={
                    "Upload-Offset": str(offset),
                    "Upload-Expires": format_expires(row["expires_at"]),
                    "Tus-Resumable": TUS_VERSION,
                },
            )


def create_app():
    store = TusStore(DB_PATH, UPLOAD_DIR)

    async def on_startup(app):
        store.cleanup_expired()
        app["session"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300))
        app["service"] = TusService(store, app["session"])

    async def on_cleanup(app):
        await app["session"].close()

    @web.middleware
    async def error_middleware(request, handler):
        try:
            return await handler(request)
        except ApiError as exc:
            return error_response(exc.status, exc.message)
        except web.HTTPException:
            raise
        except Exception as exc:
            logger.exception("unhandled error %s %s: %s", request.method, request.path, exc)
            return error_response(500, "internal error")

    async def healthz(_request):
        return web.Response(text="ok")

    def options_handler(_request):
        return web.Response(
            status=204,
            headers={
                "Tus-Resumable": TUS_VERSION,
                "Tus-Version": TUS_VERSION,
                "Tus-Extension": "creation,creation-defer-length,creation-with-upload,expiration",
            },
        )

    async def create_handler(request):
        return await request.app["service"].create(request, authenticate_request(request))

    async def head_handler(request):
        key = request.match_info["key"]
        return await request.app["service"].head(request, key)

    async def patch_handler(request):
        key = request.match_info["key"]
        return await request.app["service"].patch(request, key)

    app = web.Application(middlewares=[error_middleware], client_max_size=1024 * 1024 * 1024)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/healthz", healthz)
    app.router.add_route("OPTIONS", "/tus/attachments", options_handler)
    app.router.add_route("POST", "/tus/attachments", create_handler)
    app.router.add_route("OPTIONS", "/tus/attachments/{key}", options_handler)
    app.router.add_route("HEAD", "/tus/attachments/{key}", head_handler)
    app.router.add_route("PATCH", "/tus/attachments/{key}", patch_handler)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host=LISTEN_HOST, port=LISTEN_PORT, access_log=None)
