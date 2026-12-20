#!/usr/bin/env python3
"""Create the DynamoDB tables required by the official Signal-Server config.

Runs inside the signal-server Compose stack with the amazon/dynamodb-local image
Python interpreter. Uses only the standard library so no extra image is needed.
"""

import datetime
import functools
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

ENDPOINT = os.environ.get("DYNAMODB_ENDPOINT", "http://dynamodb-local:8000")
REGION = os.environ.get("AWS_REGION", "us-east-1")
ACCESS_KEY = os.environ.get("AWS_ACCESS_KEY_ID", "local")
SECRET_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "local")

# (table, [(hash_attribute, type), optional range attribute],
#  [(gsi_name, hash_attribute, type)]), projection is KEYS_ONLY
TABLES = [
    ("accounts", [("U", "B")], [("ul_to_u", "UL", "B")]),
    ("numbers", [("P", "S")], []),
    ("pni_assignment", [("PNI", "B")], []),
    ("usernames", [("N", "B")], []),
    ("used_link_device_tokens", [("H", "B")], []),
    ("apple_device_check", [("U", "B"), ("KID", "B")], []),
    ("apple_device_check_key_constraint", [("PK", "B")], []),
    ("backups", [("U", "B")], []),
    ("change_number_waiting_periods", [("U", "B")], []),
    ("client_releases", [("P", "S"), ("V", "S")], []),
    ("deleted_accounts", [("P", "S")], [("u_to_p", "U", "B")]),
    ("deleted_accounts_lock", [("P", "S")], []),
    ("donation_permits", [("I", "B")], []),
    ("issued_receipts", [("A", "S")], []),
    ("keys", [("U", "B"), ("DK", "B")], []),
    ("paged_pq_keys", [("U", "B"), ("D", "N")], []),
    ("repeated_use_signed_ec_pre_keys", [("U", "B"), ("D", "N")], []),
    ("repeated_use_signed_kem_pre_keys", [("U", "B"), ("D", "N")], []),
    ("pni", [("P", "S")], [("pni_to_p", "PNI", "B")]),
    ("profiles", [("U", "B"), ("V", "S")], []),
    ("profileAvatars", [("I", "B")], []),
    ("profilesV2", [("U", "B"), ("V", "B")], []),
    ("push_challenge", [("U", "B")], []),
    ("redeemed_receipts", [("S", "B")], []),
    ("registration_recovery_passwords", [("P", "S")], []),
    ("remote_configs", [("N", "S")], []),
    ("report_messages", [("H", "B")], []),
    ("sandbox_accounts", [("U", "B")], []),
    ("scheduled_jobs", [("S", "S"), ("T", "B")], []),
    ("subscriptions", [("U", "B")], [("pc_to_u", "PC", "B")]),
    ("verification_sessions", [("K", "S")], []),
    ("onetime_donations", [("P", "S")], []),
]


def _sign(key, message):
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


@functools.lru_cache(maxsize=4)
def _signing_key(datestamp):
    date_key = _sign(("AWS4" + SECRET_KEY).encode("utf-8"), datestamp)
    region_key = _sign(date_key, REGION)
    service_key = _sign(region_key, "dynamodb")
    return _sign(service_key, "aws4_request")


def dynamodb_request(target, payload):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")

    parsed = urlsplit(ENDPOINT)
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
    scope = f"{datestamp}/{REGION}/dynamodb/aws4_request"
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

    request = urllib.request.Request(
        ENDPOINT.rstrip("/") + canonical_uri,
        data=body,
        method="POST",
        headers={
            "Content-Type": content_type,
            "Host": host,
            "X-Amz-Date": amz_date,
            "X-Amz-Target": target,
            "Authorization": authorization,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {"message": raw.decode("utf-8", "replace")}
        return exc.code, data


def create_table(name, attributes, indexes):
    key_schema = [{"AttributeName": attributes[0][0], "KeyType": "HASH"}]
    if len(attributes) > 1:
        key_schema.append({"AttributeName": attributes[1][0], "KeyType": "RANGE"})
    attribute_types = dict(attributes)
    for _, index_hash, index_hash_type in indexes:
        if attribute_types.setdefault(index_hash, index_hash_type) != index_hash_type:
            raise ValueError(f"Conflicting attribute type for {name}.{index_hash}")
    payload = {
        "TableName": name,
        "AttributeDefinitions": [
            {"AttributeName": attr, "AttributeType": attr_type}
            for attr, attr_type in attribute_types.items()
        ],
        "KeySchema": key_schema,
        "ProvisionedThroughput": {"ReadCapacityUnits": 20, "WriteCapacityUnits": 20},
    }
    if indexes:
        payload["GlobalSecondaryIndexes"] = [
            {
                "IndexName": index_name,
                "KeySchema": [{"AttributeName": index_hash, "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
                "ProvisionedThroughput": {"ReadCapacityUnits": 10, "WriteCapacityUnits": 10},
            }
            for index_name, index_hash, _ in indexes
        ]
    status, data = dynamodb_request("DynamoDB_20120810.CreateTable", payload)
    if status == 200:
        return True
    error_type = data.get("__type", "")
    if status == 400 and ("ResourceInUseException" in error_type or "Table already exists" in data.get("message", "")):
        return False
    raise RuntimeError(f"CreateTable {name} failed: HTTP {status} {data}")


def list_table_names():
    status, data = dynamodb_request("DynamoDB_20120810.ListTables", {})
    if status != 200:
        return None
    return set(data.get("TableNames", []))


def wait_for_endpoint():
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            existing = list_table_names()
            if existing is not None:
                return existing
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError(f"DynamoDB endpoint did not become ready: {ENDPOINT}")


def main():
    existing = wait_for_endpoint()
    pending = [table for table in TABLES if table[0] not in existing]
    with ThreadPoolExecutor(max_workers=8) as executor:
        created_flags = list(executor.map(lambda table: create_table(*table), pending))
    created = 0
    for (name, _, _), was_created in zip(pending, created_flags):
        if was_created:
            created += 1
            print(f"created table {name}", flush=True)

    for _ in range(30):
        existing = list_table_names()
        if existing is not None and all(name in existing for name, _, _ in TABLES):
            break
        time.sleep(1)
    missing = [name for name, _, _ in TABLES if not existing or name not in existing]
    if missing:
        raise RuntimeError(f"missing DynamoDB tables after init: {missing}")
    print(f"DynamoDB ready: {len(TABLES)} tables ({created} created)", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"dynamodb init failed: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
