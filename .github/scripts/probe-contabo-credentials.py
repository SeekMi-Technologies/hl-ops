"""Print field types and presence for the same configured Contabo account as FleetBot."""

import json
import os
import re
import runpy
from urllib.parse import quote


def shape(row, storage_id, credential_id=None):
    return {
        "fields": sorted(row),
        "storage_matches": row.get("objectStorageId") == storage_id,
        "credential_id_type": type(row.get("credentialId")).__name__,
        "credential_matches": (
            str(row.get("credentialId")) == str(credential_id) if credential_id else None
        ),
        "has_access_key": bool(row.get("accessKey")),
        "has_secret_key": bool(row.get("secretKey")),
    }


def inspect():
    blob = runpy.run_path("/opt/hl-fleet/hl-ops/bin/blobstore.py")
    env = blob["load_env"](os.environ)
    api = blob["ContaboApi"](env)
    storage = api.storage(env.get("CONTABO_OBJECT_STORAGE_ID", ""))
    admin = api.user_by_email(api.api_user)
    if admin is None:
        raise RuntimeError("configured operator missing")
    storage_id = storage["objectStorageId"]
    user = f"/v1/users/{quote(admin['userId'], safe='')}"
    root = f"{user}/object-storages"
    for source, path in (("current", f"{root}/credentials"),
                         ("legacy", f"{user}/object-storage-credentials")):
        try:
            rows = api.call("GET", path)["data"]
        except blob["BlobError"] as exc:
            match = re.search(r"HTTP (\d{3})\b", str(exc))
            print(json.dumps({"list": source, "http_status": match[1] if match else None}))
            continue
        matching = [r for r in rows if r.get("objectStorageId") == storage_id]
        print(json.dumps({"list": source, "rows": len(rows),
                          "matching": [shape(r, storage_id) for r in matching]}))
        for row in matching:
            credential_id = str(row.get("credentialId", ""))
            if not re.fullmatch(r"[1-9][0-9]{0,18}", credential_id):
                continue
            detail_path = f"{root}/{quote(storage_id, safe='')}/credentials/{credential_id}"
            try:
                details = api.call("GET", detail_path)["data"]
            except blob["BlobError"] as exc:
                match = re.search(r"HTTP (\d{3})\b", str(exc))
                print(json.dumps({"detail": source, "http_status": match[1] if match else None}))
                continue
            print(json.dumps({"detail": source,
                              "rows": [shape(r, storage_id, credential_id) for r in details]}))


if __name__ == "__main__":
    try:
        inspect()
    except Exception as exc:
        # Provider error bodies and credential values stay inside the fleet bot process.
        print(json.dumps({"probe_error_type": type(exc).__name__}))
        raise SystemExit(1) from None
