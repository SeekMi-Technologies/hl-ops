"""bin/blobstore.py — the per-org artifact bucket's lifecycle, against fakes.

The live behaviour these encode (Contabo S3 roles reach every bucket; a NotPrincipal deny
isolates; a deleted user's keys die within ~10 s) was measured against the real store on
2026-10-03; here we pin what the script does with it.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("blobstore", ROOT / "bin" / "blobstore.py")
blobstore = importlib.util.module_from_spec(spec)
sys.modules["blobstore"] = blobstore
spec.loader.exec_module(blobstore)

STORAGE = {"objectStorageId": "st-1", "s3Url": "https://usc1.contabostorage.com",
           "s3TenantId": "tenant1"}
ADMIN = {"userId": "u-admin", "email": "ops@x.co",
         "roles": [{"roleId": 1, "customerId": "15258631"}]}


@pytest.mark.parametrize("detail_required", [True, False])
def test_s3_keys_reads_the_matching_storage_credential(monkeypatch, detail_required):
    api = object.__new__(blobstore.ContaboApi)
    path = "/v1/users/u-admin/object-storages"
    keys = {"accessKey": "fixture-access", "secretKey": "fixture-secret"}
    entry = {"objectStorageId": "st-1", "credentialId": 42}
    if not detail_required:
        entry.update(keys)
    calls = []

    def call(method, route):
        calls.append((method, route))
        if route == f"{path}/credentials":
            return {"data": [{"objectStorageId": "other", "credentialId": 11}, entry]}
        assert route == f"{path}/st-1/credentials/42"
        return {"data": [{**entry, **keys}]}

    monkeypatch.setattr(api, "call", call)

    assert api.s3_keys("u-admin", "st-1") == ("fixture-access", "fixture-secret")
    expected = [("GET", f"{path}/credentials")]
    if detail_required:
        expected.append(("GET", f"{path}/st-1/credentials/42"))
    assert calls == expected


def test_s3_keys_rejects_details_for_a_different_storage(monkeypatch):
    api = object.__new__(blobstore.ContaboApi)
    responses = iter([
        {"data": [{"objectStorageId": "st-1", "credentialId": 42}]},
        {"data": [{"objectStorageId": "other", "credentialId": 42,
                   "accessKey": "fixture-access", "secretKey": "fixture-secret"}]},
    ])
    monkeypatch.setattr(api, "call", lambda *_: next(responses))

    with pytest.raises(blobstore.BlobError, match="no usable S3 keys"):
        api.s3_keys("u-admin", "st-1")


class FakeApi:
    def __init__(self):
        self.api_user = "ops@x.co"
        self.users_ = [dict(ADMIN)]
        self.log: list[str] = []

    def storage(self, storage_id=""):
        return STORAGE

    def users(self):
        return self.users_

    def user_by_email(self, email):
        return next((u for u in self.users_ if u["email"] == email), None)

    def role_id(self, name):
        assert name == "S3 Read and Write"
        return 3

    def create_user(self, *, email, last_name, role_id):
        uid = f"u-{last_name}"
        self.users_.append({"userId": uid, "email": email, "roles": []})
        self.log.append(f"create_user {last_name} role={role_id}")
        return uid

    def delete_user(self, user_id):
        self.users_ = [u for u in self.users_ if u["userId"] != user_id]
        self.log.append(f"delete_user {user_id}")

    def s3_keys(self, user_id, storage_id, *, wait_s=0):
        return (f"AK-{user_id}", f"SK-{user_id}")


class FakeS3:
    def __init__(self, log):
        self.buckets: dict[str, dict] = {}
        self.policies: dict[str, dict] = {}
        self.log = log

    def _err(self, code):
        return ClientError({"Error": {"Code": code}}, "op")

    def create_bucket(self, Bucket):
        if Bucket in self.buckets:
            raise self._err("BucketAlreadyOwnedByYou")
        self.buckets[Bucket] = {}
        self.log.append(f"create_bucket {Bucket}")

    def put_bucket_policy(self, Bucket, Policy):
        self.policies[Bucket] = json.loads(Policy)

    def list_buckets(self):
        return {"Buckets": [{"Name": b} for b in self.buckets]}

    def get_paginator(self, op):
        s3 = self

        class P:
            def paginate(self, Bucket):
                if Bucket not in s3.buckets:
                    raise s3._err("NoSuchBucket")
                if op == "list_objects_v2":
                    return [{"Contents": [{"Key": k} for k in s3.buckets[Bucket]]}]
                return [{"Uploads": []}]
        return P()

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.buckets[Bucket].pop(o["Key"], None)

    def abort_multipart_upload(self, **_):
        pass

    def delete_bucket(self, Bucket):
        assert not self.buckets[Bucket], "a bucket must be emptied first"
        del self.buckets[Bucket]
        self.log.append(f"delete_bucket {Bucket}")


@pytest.fixture
def store(monkeypatch):
    api = FakeApi()
    s3 = FakeS3(api.log)
    monkeypatch.setattr(blobstore, "s3_client", lambda *a, **k: s3)
    secrets: dict[str, str] = {}
    monkeypatch.setattr(blobstore, "_docker_secret",
                        lambda name, value: secrets.__setitem__(name, value))
    st = blobstore.BlobStore({}, api=api)
    return st, api, s3, secrets


def test_ensure_creates_user_bucket_policy_and_secrets(store):
    st, api, s3, secrets = store
    st.ensure("acme")
    assert "hl-acme" in s3.buckets
    assert "create_user hl-acme role=3" in api.log
    assert secrets == {"acme_blob_access_key": "AK-u-hl-acme",
                       "acme_blob_secret_key": "SK-u-hl-acme"}
    [stmt] = s3.policies["hl-acme"]["Statement"]
    assert stmt["Effect"] == "Deny" and stmt["Action"] == "s3:*"
    assert stmt["Resource"] == ["arn:aws:s3:::hl-acme", "arn:aws:s3:::hl-acme/*"]
    assert stmt["NotPrincipal"]["AWS"] == [
        "arn:aws:iam::tenant1:user/15258631:u-admin",
        "arn:aws:iam::tenant1:user/15258631:u-hl-acme"]


def test_ensure_is_idempotent(store):
    st, api, s3, _ = store
    st.ensure("acme")
    st.ensure("acme")
    assert api.log.count("create_user hl-acme role=3") == 1
    assert api.log.count("create_bucket hl-acme") == 1


def test_each_bucket_admits_only_its_own_org(store):
    st, _, s3, _ = store
    st.ensure("acme")
    st.ensure("iris")
    acme = s3.policies["hl-acme"]["Statement"][0]["NotPrincipal"]["AWS"]
    iris = s3.policies["hl-iris"]["Statement"][0]["NotPrincipal"]["AWS"]
    assert not any("u-hl-iris" in a for a in acme)
    assert not any("u-hl-acme" in a for a in iris)


def test_teardown_revokes_the_user_before_touching_the_bucket(store):
    st, api, s3, _ = store
    st.ensure("acme")
    s3.buckets["hl-acme"] = {"sha256/aa": b"1", "sha256/bb": b"2"}
    st.teardown("acme")
    tail = api.log[-2:]
    assert tail == ["delete_user u-hl-acme", "delete_bucket hl-acme"]
    assert "hl-acme" not in s3.buckets and api.user_by_email(st.email("acme")) is None


def test_teardown_is_idempotent(store):
    st, _, _, _ = store
    st.ensure("acme")
    st.teardown("acme")
    st.teardown("acme")          # nothing left: no error


def test_audit_flags_stray_buckets_and_missing_ones(store):
    st, _, s3, _ = store
    st.ensure("acme")
    s3.buckets["hl-acme-rogue"] = {}
    assert st.audit(["acme", "iris"]) == [
        "bucket hl-acme-rogue belongs to no org in orgs/", "org iris has no bucket"]


def test_user_email_defaults_to_a_plus_address_of_the_api_user(store):
    st, _, _, _ = store
    assert st.email("acme") == "ops+hl-acme@x.co"
    st.env["BLOB_USER_EMAIL"] = "hl-{org}@ops.example"
    assert st.email("acme") == "hl-acme@ops.example"


def test_configured_needs_all_four_api_credentials():
    full = {k: "x" for k in ("CONTABO_CLIENT_ID", "CONTABO_CLIENT_SECRET",
                             "CONTABO_API_USER", "CONTABO_API_PASSWORD")}
    assert blobstore.configured(full)
    assert not blobstore.configured({**full, "CONTABO_API_PASSWORD": ""})


def test_env_file_supplies_only_contabo_keys_and_never_overrides(tmp_path):
    """bin/_blob.sh runs this inside the fleet bot for a CD deploy, pointing it at the bot's
    fleetbot_contabo_env secret — which must not be able to smuggle PATH or anything else
    in, nor beat what the environment already says."""
    env_file = tmp_path / "contabo.env"
    env_file.write_text("# creds\nCONTABO_CLIENT_ID='cid'\nCONTABO_API_USER=file@x.co\n"
                        "PATH=/evil\n\nCONTABO_API_PASSWORD=\"pw\"\n")
    env = blobstore.load_env({"CONTABO_ENV_FILE": str(env_file), "PATH": "/usr/bin",
                              "CONTABO_API_USER": "env@x.co"})
    assert env["CONTABO_CLIENT_ID"] == "cid"
    assert env["CONTABO_API_PASSWORD"] == "pw"
    assert env["CONTABO_API_USER"] == "env@x.co"
    assert env["PATH"] == "/usr/bin"


def test_no_env_file_means_the_environment_as_is():
    assert blobstore.load_env({"A": "1"}) == {"A": "1"}
