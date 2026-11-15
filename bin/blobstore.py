#!/usr/bin/env python3
"""Per-org artifact blob store on Contabo Object Storage — provision, tear down, audit.

Each org gets its OWN bucket and its OWN Contabo user, created with the org and deleted
with it — the same lifecycle as its database (provision.sh / deprovision.sh):

    ensure <org>     bucket hl-<org> + user hl-<org> (role "S3 Read and Write") + the
                     isolation policy + docker secrets <org>_blob_access_key/_secret_key
    teardown <org>   delete the user FIRST (its S3 keys die within ~10 s), then empty and
                     delete the bucket. Immediate — no grace period, matching the DB drop.
    audit            buckets that belong to no org in orgs/ (an org's keys CAN create
                     buckets; Contabo has no way to forbid it), and orgs with no bucket

Isolation: Contabo's S3 roles reach EVERY bucket in the account, so the boundary is each
bucket's policy — Deny s3:* to everyone except the account admin and that org's user
(NotPrincipal). Self-contained per bucket: provisioning org B never edits org A's policy.
Verified against the live store 2026-10-03 (cross-org reads and writes AccessDenied, the
admin unaffected, a deleted user's keys rejected within ~10 s).

The org's keys never touch git: Contabo is their source of truth, and `ensure` reads them
from the API and writes the docker secrets directly. render.py sets HL_BLOB_BUCKET only
when those secrets exist, so an org without a bucket simply has no save_artifact tool.

Operator-side ONLY. The env carries the Contabo management API credentials, which control
the whole account (servers included) — never an app container:
    CONTABO_CLIENT_ID, CONTABO_CLIENT_SECRET, CONTABO_API_USER, CONTABO_API_PASSWORD
    CONTABO_OBJECT_STORAGE_ID   which object storage (default: the only one)
    CONTABO_ENV_FILE            a dotenv to read the CONTABO_* above from (the fleet bot's
                                /run/secrets/fleetbot_contabo_env, when bin/_blob.sh runs
                                this in the bot's container for a CD deploy); the
                                environment wins over the file
    BLOB_USER_EMAIL             per-org user email template, default
                                <api-user-local>+hl-{org}@<api-user-domain>
Runs in the fleet bot image (python 3.12 + boto3); the manager's own python is too old.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

API = "https://api.contabo.com"
TOKEN_URL = "https://auth.contabo.com/auth/realms/contabo/protocol/openid-connect/token"
S3_READ_WRITE_ROLE = "S3 Read and Write"
ROOT = Path(__file__).resolve().parent.parent
# A new user's S3 keys appear a few seconds after the user does (measured ~5 s).
KEY_WAIT_S = 60


class BlobError(Exception):
    pass


def bucket_name(org: str) -> str:
    return f"hl-{org}"


def user_last_name(org: str) -> str:
    return f"hl-{org}"


def isolation_policy(bucket: str, *, tenant: str, customer: str,
                     allowed_user_ids: list[str]) -> dict:
    """Deny everything on this bucket to everyone but the listed Contabo users."""
    def arn(uid: str) -> str:
        return f"arn:aws:iam::{tenant}:user/{customer}:{uid}"

    return {"Version": "2012-10-17", "Statement": [{
        "Sid": "OnlyThisOrgAndTheAdmin",
        "Effect": "Deny",
        "Action": "s3:*",
        "Resource": [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"],
        "NotPrincipal": {"AWS": [arn(u) for u in allowed_user_ids]},
    }]}


class ContaboApi:
    """The management API (users, roles, credentials, object storages). stdlib only."""

    def __init__(self, env: dict[str, str]) -> None:
        self.api_user = env["CONTABO_API_USER"]
        body = urllib.parse.urlencode({
            "grant_type": "password", "client_id": env["CONTABO_CLIENT_ID"],
            "client_secret": env["CONTABO_CLIENT_SECRET"],
            "username": self.api_user, "password": env["CONTABO_API_PASSWORD"],
        }).encode()
        token = self._json(urllib.request.Request(TOKEN_URL, data=body, method="POST"))
        self._auth = f"Bearer {token['access_token']}"

    @staticmethod
    def _json(req: urllib.request.Request) -> dict:
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode(errors="replace")
            raise BlobError(f"{req.get_method()} {req.full_url}: HTTP {exc.code} {detail}") \
                from None
        return json.loads(raw) if raw else {}

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        headers = {"Authorization": self._auth, "x-request-id": str(uuid.uuid4())}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            API + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers)
        return self._json(req)

    def storage(self, storage_id: str = "") -> dict:
        rows = self.call("GET", "/v1/object-storages")["data"]
        if storage_id:
            rows = [r for r in rows if r["objectStorageId"] == storage_id]
        if len(rows) != 1:
            raise BlobError(f"expected exactly one object storage, found {len(rows)} — "
                            "set CONTABO_OBJECT_STORAGE_ID")
        return rows[0]

    def users(self) -> list[dict]:
        return self.call("GET", "/v1/users?size=1000")["data"]

    def user_by_email(self, email: str) -> dict | None:
        return next((u for u in self.users() if u.get("email") == email), None)

    def role_id(self, name: str) -> int:
        for role in self.call("GET", "/v1/roles")["data"]:
            if role["name"] == name:
                return int(role["roleId"])
        raise BlobError(f"no Contabo role named {name!r}")

    def create_user(self, *, email: str, last_name: str, role_id: int) -> str:
        data = self.call("POST", "/v1/users", {
            "firstName": "hl", "lastName": last_name, "email": email, "enabled": True,
            "totp": False, "locale": "en", "roles": [role_id]})["data"]
        return data[0]["userId"]

    def delete_user(self, user_id: str) -> None:
        self.call("DELETE", f"/v1/users/{user_id}")

    def s3_keys(self, user_id: str, storage_id: str, *, wait_s: float = 0) -> tuple[str, str]:
        deadline = time.monotonic() + wait_s
        while True:
            rows: list[dict] = []
            # The path has moved between API versions; the old one still answers.
            for path in (f"/v1/users/{user_id}/object-storages/credentials",
                         f"/v1/users/{user_id}/object-storage-credentials"):
                try:
                    rows = self.call("GET", path)["data"]
                    break
                except BlobError:
                    continue
            entry = next((r for r in rows if r.get("objectStorageId") == storage_id), None)
            if entry is not None:
                # Current list responses contain metadata. Older responses may include the pair.
                keys = _s3_key_pair(entry)
                if keys is not None:
                    return keys
                credential_id = entry.get("credentialId")
                if type(credential_id) is int and credential_id > 0:
                    detail_path = (f"/v1/users/{user_id}/object-storages/{storage_id}"
                                   f"/credentials/{credential_id}")
                    for detail in self.call("GET", detail_path).get("data", []):
                        if (detail.get("objectStorageId") == storage_id
                                and detail.get("credentialId") == credential_id):
                            keys = _s3_key_pair(detail)
                            if keys is not None:
                                return keys
            if time.monotonic() >= deadline:
                raise BlobError(f"user {user_id} has no usable S3 keys for {storage_id} yet")
            time.sleep(3)


def _s3_key_pair(row: dict) -> tuple[str, str] | None:
    access, secret = row.get("accessKey"), row.get("secretKey")
    if isinstance(access, str) and access and isinstance(secret, str) and secret:
        return access, secret
    return None


def s3_client(endpoint: str, access_key: str, secret_key: str):
    import boto3
    from botocore.config import Config

    # Path-style: Contabo bucket subdomains do not resolve (measured 2026-10-03).
    return boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                        aws_access_key_id=access_key, aws_secret_access_key=secret_key,
                        config=Config(s3={"addressing_style": "path"},
                                      signature_version="s3v4"))


def empty_bucket(s3, bucket: str) -> int:
    """Delete every object and abort every unfinished upload. Returns objects deleted."""
    deleted = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
            deleted += len(keys)
    for page in s3.get_paginator("list_multipart_uploads").paginate(Bucket=bucket):
        for up in page.get("Uploads", []):
            s3.abort_multipart_upload(Bucket=bucket, Key=up["Key"], UploadId=up["UploadId"])
    return deleted


def _docker_secret(name: str, value: str) -> None:
    """Create (or rotate) one docker secret — secrets.sh's semantics: an in-use secret
    cannot be removed, so it is kept as is."""
    exists = subprocess.run(["docker", "secret", "inspect", name],
                            capture_output=True).returncode == 0
    if exists:
        if subprocess.run(["docker", "secret", "rm", name],
                          capture_output=True).returncode != 0:
            # Not "kept"/"secret …": the bot's stage markers would read those as secrets.sh
            # and move its card back a stage (bot/provisioner.py _MARKERS).
            print(f"  blob key {name} in use — unchanged")
            return
    subprocess.run(["docker", "secret", "create", name, "-"], input=value.encode(),
                   capture_output=True, check=True)
    print(f"  blob key {name} stored")


def _docker_secret_exists(name: str) -> bool:
    return subprocess.run(["docker", "secret", "inspect", name],
                          capture_output=True).returncode == 0


class BlobStore:
    def __init__(self, env: dict[str, str], *, api: ContaboApi | None = None) -> None:
        self.env = env
        self.api = api or ContaboApi(env)
        self.storage = self.api.storage(env.get("CONTABO_OBJECT_STORAGE_ID", ""))
        self.storage_id = self.storage["objectStorageId"]
        self.endpoint = self.storage["s3Url"]
        self.tenant = self.storage["s3TenantId"]
        admin = self.api.user_by_email(self.api.api_user)
        if admin is None:
            raise BlobError("the API user is not in the user list")
        self.admin_id = admin["userId"]
        self.customer = str(next((r.get("customerId") for r in admin.get("roles") or []
                                  if r.get("customerId")), "")) or env.get(
                                      "CONTABO_CUSTOMER_ID", "")
        if not self.customer:
            raise BlobError("could not determine the Contabo customer id — set "
                            "CONTABO_CUSTOMER_ID")
        self.admin_s3 = s3_client(self.endpoint, *self.api.s3_keys(self.admin_id,
                                                                    self.storage_id))

    def email(self, org: str) -> str:
        template = self.env.get("BLOB_USER_EMAIL", "")
        if template:
            return template.format(org=org)
        local, domain = self.api.api_user.split("@", 1)
        return f"{local}+hl-{org}@{domain}"

    def ensure(self, org: str, *, materialize: bool = True) -> None:
        from botocore.exceptions import ClientError

        bucket = bucket_name(org)
        user = self.api.user_by_email(self.email(org))
        if user is None:
            user_id = self.api.create_user(email=self.email(org),
                                           last_name=user_last_name(org),
                                           role_id=self.api.role_id(S3_READ_WRITE_ROLE))
            print(f"  user {user_last_name(org)} created")
        else:
            user_id = user["userId"]
            print(f"  user {user_last_name(org)} exists")
        try:
            self.admin_s3.create_bucket(Bucket=bucket)
            print(f"  bucket {bucket} created")
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou",
                                                     "BucketAlreadyExists"):
                raise
            print(f"  bucket {bucket} exists")
        policy = isolation_policy(bucket, tenant=self.tenant, customer=self.customer,
                                  allowed_user_ids=[self.admin_id, user_id])
        self.admin_s3.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
        print(f"  policy on {bucket}: only the admin and {user_last_name(org)}")
        access, secret = self.api.s3_keys(user_id, self.storage_id, wait_s=KEY_WAIT_S)
        if materialize:
            _docker_secret(f"{org}_blob_access_key", access)
            _docker_secret(f"{org}_blob_secret_key", secret)

    def teardown(self, org: str) -> None:
        from botocore.exceptions import ClientError

        user = self.api.user_by_email(self.email(org))
        if user is not None:
            # FIRST: nothing can write while the bucket is being emptied.
            self.api.delete_user(user["userId"])
            print(f"  user {user_last_name(org)} deleted")
        else:
            print(f"  user {user_last_name(org)} already gone")
        bucket = bucket_name(org)
        try:
            n = empty_bucket(self.admin_s3, bucket)
            self.admin_s3.delete_bucket(Bucket=bucket)
            print(f"  bucket {bucket} deleted ({n} objects)")
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchBucket":
                raise
            print(f"  bucket {bucket} already gone")

    def audit(self, orgs: list[str]) -> list[str]:
        """Problems, as lines: buckets no org owns, and orgs whose bucket is missing."""
        names = {b["Name"] for b in self.admin_s3.list_buckets()["Buckets"]}
        expected = {bucket_name(o) for o in orgs}
        problems = [f"bucket {b} belongs to no org in orgs/" for b in sorted(names - expected)]
        problems += [f"org {o} has no bucket" for o in sorted(orgs)
                     if bucket_name(o) not in names]
        return problems


def _orgs() -> list[str]:
    return sorted(p.parent.name for p in (ROOT / "orgs").glob("*/config.toml"))


def load_env(environ: dict[str, str]) -> dict[str, str]:
    """The environment, under the CONTABO_* lines of $CONTABO_ENV_FILE if one is named.

    Only CONTABO_ keys pass (bot/config.py's _dotenv filter), so the file can never smuggle
    PATH or anything else in; a key already in the environment is never overridden."""
    env = dict(environ)
    path = env.get("CONTABO_ENV_FILE", "")
    if not path:
        return env
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = (part.strip() for part in line.split("=", 1))
            if key.startswith("CONTABO_") and not env.get(key):
                env[key] = value.strip("\"'")
    return env


def configured(env: dict[str, str]) -> bool:
    return all(env.get(k) for k in ("CONTABO_CLIENT_ID", "CONTABO_CLIENT_SECRET",
                                    "CONTABO_API_USER", "CONTABO_API_PASSWORD"))


def main(argv: list[str]) -> int:
    usage = "usage: blobstore.py {ensure <org>|teardown <org>|audit|configured}"
    if not argv:
        print(usage, file=sys.stderr)
        return 2
    env = load_env(dict(os.environ))
    if argv[0] == "configured":
        return 0 if configured(env) else 1
    if not configured(env):
        print("blobstore: CONTABO_* credentials are not set", file=sys.stderr)
        return 3
    store = BlobStore(env)
    if argv[0] == "ensure" and len(argv) == 2:
        print(f"blob store for {argv[1]}")
        store.ensure(argv[1])
    elif argv[0] == "teardown" and len(argv) == 2:
        print(f"tearing down blob store for {argv[1]}")
        store.teardown(argv[1])
    elif argv[0] == "audit":
        problems = store.audit(_orgs())
        for line in problems:
            print(line)
        return 1 if problems else 0
    else:
        print(usage, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BlobError as exc:
        print(f"blobstore: {exc}", file=sys.stderr)
        sys.exit(1)
