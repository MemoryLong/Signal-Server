#!/usr/bin/env python3
"""Local contact-discovery lookup service for self-hosted integration testing.

Reads Signal's local DynamoDB `numbers` and `accounts` tables and exposes a
small HTTP API compatible with the patched client. It does not perform SGX,
DCAP, remote attestation, or enclave proof validation.
"""

import asyncio
import base64
import datetime
import functools
import hashlib
import hmac
import json
import logging
import os
import urllib.parse
import uuid

import aiohttp
from aiohttp import web

DYNAMODB_ENDPOINT = os.environ.get("DYNAMODB_ENDPOINT", "http://dynamodb-local:8000")
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
ACCESS_KEY = os.environ.get("AWS_ACCESS_KEY_ID", os.environ.get("S3_ACCESS_KEY", "local"))
SECRET_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", os.environ.get("S3_SECRET_KEY", "local"))
LISTEN_HOST = os.environ.get("DIRECTORY_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("DIRECTORY_LISTEN_PORT", "8090"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("local-directory")


def _sign(key, message):
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


@functools.lru_cache(maxsize=4)
def _signing_key(datestamp):
    date_key = _sign(("AWS4" + SECRET_KEY).encode("utf-8"), datestamp)
    region_key = _sign(date_key, AWS_REGION)
    service_key = _sign(region_key, "dynamodb")
    return _sign(service_key, "aws4_request")


def signed_dynamodb_headers(target, body):
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    parsed = urllib.parse.urlsplit(DYNAMODB_ENDPOINT)
    host = parsed.netloc
    canonical_uri = parsed.path or "/"
    content_type = "application/x-amz-json-1.0"
    canonical_headers = (
        f"content-type:{content_type}\n"
        f"host:{host}\n"
        f"x-amz-date:{amz_date}\n"
        f"x-amz-target:{target}\n"
    )
    signed_headers = "content-type;host;x-amz-date;x-amz-target"
    canonical_request = "\n".join(
        [
            "POST",
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            hashlib.sha256(body).hexdigest(),
        ]
    )
    scope = f"{datestamp}/{AWS_REGION}/dynamodb/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signature = hmac.new(_signing_key(datestamp), string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    authorization = (
        f"AWS4-HMAC-SHA256 Credential={ACCESS_KEY}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return {
        "Content-Type": content_type,
        "Host": host,
        "X-Amz-Date": amz_date,
        "X-Amz-Target": target,
        "Authorization": authorization,
    }


class DynamoClient:
    def __init__(self, session):
        self.session = session

    async def batch_get(self, table, keys, projection=None):
        items = []
        # DynamoDB BatchGetItem accepts at most 100 keys per request.
        for start in range(0, len(keys), 100):
            pending = list(keys[start:start + 100])
            for attempt in range(10):
                if not pending:
                    break
                table_req = {"Keys": pending}
                if projection:
                    table_req["ProjectionExpression"] = projection
                payload = {"RequestItems": {table: table_req}}
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                headers = signed_dynamodb_headers("DynamoDB_20120810.BatchGetItem", body)
                async with self.session.post(DYNAMODB_ENDPOINT, data=body, headers=headers) as response:
                    raw = await response.read()
                    if response.status != 200:
                        raise RuntimeError(f"DynamoDB BatchGetItem {table} failed: HTTP {response.status} {raw[:300]!r}")
                    data = json.loads(raw) if raw else {}
                items.extend(data.get("Responses", {}).get(table, []))
                pending = data.get("UnprocessedKeys", {}).get(table, {}).get("Keys", [])
                if pending:
                    await asyncio.sleep(0.05 * (attempt + 1))
            if pending:
                raise RuntimeError(f"DynamoDB BatchGetItem {table} left unprocessed keys")
        return items


def binary_uuid(item, attr):
    raw = item.get(attr, {}).get("B")
    if not isinstance(raw, str):
        return None
    try:
        value = base64.b64decode(raw, validate=True)
    except Exception:
        return None
    if len(value) != 16:
        return None
    return str(uuid.UUID(bytes=value))


def parse_basic_auth(header):
    if not header:
        return None
    parts = header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except Exception:
        return None
    if ":" not in decoded:
        return None
    username, password = decoded.split(":", 1)
    if not username:
        return None
    return username, password


def unauthorized():
    return web.Response(
        status=401,
        text="unauthorized",
        headers={"WWW-Authenticate": 'Basic realm="local-directory"'},
    )


def extract_e164s(payload):
    ordered = []

    def add(values):
        if not isinstance(values, list):
            return
        for value in values:
            if isinstance(value, str) and value and value not in seen:
                seen.add(value)
                ordered.append(value)

    seen = set()
    add(payload.get("e164s"))
    add(payload.get("previousE164s"))
    add(payload.get("newE164s"))
    return ordered


async def lookup(payload, dynamo):
    e164s = extract_e164s(payload)
    numbers = await dynamo.batch_get(
        "numbers",
        [{"P": {"S": e164}} for e164 in e164s],
    )
    e164_to_aci = {}
    aci_to_raw_u = {}
    for item in numbers:
        e164 = item.get("P", {}).get("S")
        raw_u = item.get("U", {}).get("B")
        aci = binary_uuid(item, "U")
        if isinstance(e164, str) and aci and isinstance(raw_u, str):
            e164_to_aci[e164] = aci
            aci_to_raw_u[aci] = raw_u

    unique_acis = list(dict.fromkeys(e164_to_aci.values()))
    aci_to_pni = {}
    if unique_acis:
        accounts = await dynamo.batch_get(
            "accounts",
            [{"U": {"B": aci_to_raw_u[aci]}} for aci in unique_acis],
        )
        for item in accounts:
            aci = binary_uuid(item, "U")
            if not aci:
                continue
            pni = binary_uuid(item, "PNI")
            if pni:
                aci_to_pni[aci] = pni

    results = {}
    for e164 in e164s:
        aci = e164_to_aci.get(e164)
        if not aci:
            continue
        entry = {"aci": aci}
        pni = aci_to_pni.get(aci)
        if pni:
            entry["pni"] = pni
        results[e164] = entry

    token = payload.get("token")
    if not isinstance(token, str) or not token:
        token = base64.b64encode(os.urandom(32)).decode("ascii")
    return {"results": results, "token": token}, len(e164s)


def create_app():
    app = web.Application(client_max_size=2 * 1024 * 1024)

    async def healthz(_request):
        return web.Response(text="ok")

    async def lookup_handler(request):
        auth = parse_basic_auth(request.headers.get("Authorization"))
        if auth is None:
            return unauthorized()
        username, _ = auth
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "invalid json"}, status=400)
        dynamo = request.app["dynamo"]
        try:
            response, query_count = await lookup(payload, dynamo)
        except Exception as exc:
            logger.exception("lookup failed user=%s: %s", username, exc)
            return web.json_response({"error": "lookup failed"}, status=502)
        logger.info("lookup user=%s requested=%d found=%d", username, query_count, len(response["results"]))
        return web.json_response(response)

    async def on_startup(app):
        app["session"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        app["dynamo"] = DynamoClient(app["session"])

    async def on_cleanup(app):
        await app["session"].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/healthz", healthz)
    app.router.add_post("/v1/local-directory/lookup", lookup_handler)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host=LISTEN_HOST, port=LISTEN_PORT, access_log=None)
