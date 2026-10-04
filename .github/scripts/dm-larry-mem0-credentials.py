"""Recover only the two approved Larry bootstrap credentials into their owner's DM.

Run inside the current fleet operator. No provisioning, password reset, service
update, group message, or plaintext artifact. Inspect never decrypts credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

EMAIL = "ziyue.yin908@gmail.com"
ORGS = ("larry13mem0", "larry14mem0")
NAMES = {"ziyue yin", "yin ziyue", "ziyue", "子越", "尹子越"}


class DeliveryError(Exception):
    pass


def request(url: str, *, token: str = "", body: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(), headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        # Never include response/request bodies: a message can contain a password.
        try:
            error_code = json.load(exc).get("code")
        except (ValueError, AttributeError):
            error_code = None
        raise DeliveryError(f"HTTP status {exc.code}, API code {error_code}") from None
    except (urllib.error.URLError, TimeoutError, ValueError):
        raise DeliveryError("Network or JSON response failure") from None
    if result.get("code", 0) != 0:
        raise DeliveryError(f"API code {result.get('code')}")
    return result


def select_recipient(
    candidates: list[dict], allowed: frozenset[str], expected: str
) -> dict:
    unique = {
        row["open_id"]: row for row in candidates if row.get("open_id") in allowed
    }
    if len(unique) != 1:
        raise DeliveryError(
            "Owner identity is missing or ambiguous; no credentials sent"
        )
    recipient = next(iter(unique.values()))
    if expected and recipient["open_id"] != expected:
        raise DeliveryError("Resolved owner differs from the reviewed recipient")
    return recipient


def resolve_candidates(cfg, api: str, token: str) -> list[dict]:
    candidates = []
    try:
        data = request(
            f"{api}/contact/v3/users/batch_get_id?user_id_type=open_id",
            token=token,
            body={"emails": [EMAIL], "include_resigned": False},
        ).get("data", {})
        for user in data.get("user_list", []):
            if user.get("email", "").casefold() == EMAIL and user.get("user_id"):
                candidates.append(
                    {
                        "open_id": user["user_id"],
                        "identity": EMAIL,
                        "evidence": "email_lookup",
                    }
                )
    except DeliveryError as exc:
        print(f"Email lookup unavailable: {exc}", flush=True)
    if candidates:
        return candidates
    page = ""
    while True:
        url = (
            f"{api}/im/v1/chats/{cfg.ops_chat_id}/members"
            "?member_id_type=open_id&page_size=100"
        )
        if page:
            url += f"&page_token={urllib.parse.quote(page)}"
        data = request(url, token=token).get("data", {})
        for user in data.get("items", []):
            if user.get("member_id") in cfg.allowed_open_ids:
                print(
                    json.dumps(
                        {
                            "allowed_operator": user.get("member_id"),
                            "display_name": user.get("name", ""),
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            if user.get("name", "").strip().casefold() in NAMES:
                candidates.append(
                    {
                        "open_id": user.get("member_id"),
                        "identity": user["name"],
                        "evidence": "ops_chat_member",
                    }
                )
        if not data.get("has_more"):
            break
        next_page = data.get("page_token", "")
        if not next_page or next_page == page:
            raise DeliveryError("Invalid chat-member pagination")
        page = next_page
    return candidates


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("inspect", "send"))
    parser.add_argument("--recipient-open-id", default="")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    from bot.config import load
    from bot.orggen import read_admin_creds

    cfg = load()
    if cfg.dry_run or cfg.domain != "olatech.ai":
        raise DeliveryError("Refusing an unexpected fleet configuration")
    if cfg.feishu_domain not in ("feishu", "lark"):
        raise DeliveryError("Unexpected messaging domain")
    api = (
        "https://open.larksuite.com/open-apis"
        if cfg.feishu_domain == "lark"
        else "https://open.feishu.cn/open-apis"
    )
    auth = request(
        f"{api}/auth/v3/tenant_access_token/internal",
        body={
            "app_id": cfg.feishu_app_id,
            "app_secret": cfg.feishu_app_secret,
        },
    )
    token = auth.get("tenant_access_token")
    if not token:
        raise DeliveryError("Messaging authentication returned no token")
    recipient = select_recipient(
        resolve_candidates(cfg, api, token),
        cfg.allowed_open_ids,
        args.recipient_open_id,
    )
    print(
        json.dumps(
            {
                "messaging_domain": cfg.feishu_domain,
                "app_id": cfg.feishu_app_id,
                "recipient": recipient,
                "orgs": ORGS,
                "mode": args.mode,
            }
        ),
        flush=True,
    )
    if args.mode == "inspect":
        for org in ORGS:
            if not (root / "orgs" / org / "secrets.enc").is_file():
                raise DeliveryError(f"Missing encrypted credentials for {org}")
        print(
            "Identity and encrypted files checked; no decryption or messages",
            flush=True,
        )
        return
    if not args.recipient_open_id:
        raise DeliveryError("Send requires the recipient reviewed in inspect mode")
    credentials = []
    # Validate both first; never deliver a stale initial password or reset an account.
    for org in ORGS:
        creds = await read_admin_creds(root, org, cfg.age_key)
        if not creds or creds[0] != EMAIL:
            raise DeliveryError(f"Unexpected administrator identity for {org}")
        email, password = creds
        print(f"::add-mask::{password}", flush=True)
        login = request(
            f"https://{org}.hl.olatech.ai/auth/login",
            body={"email": email, "password": password},
        )
        if (
            login.get("user", {}).get("email") != EMAIL
            or login["user"].get("role") != "owner"
        ):
            raise DeliveryError(f"Administrator login check failed for {org}")
        credentials.append((org, email, password))
        print(f"{org}: existing administrator credentials verified", flush=True)
    for org, email, password in credentials:
        label = "Larry-1.3-Mem0" if org == ORGS[0] else "Larry-1.4-Mem0"
        text = (
            f"{label} 首次登录凭据（补发）\n"
            f"网址：https://{org}.hl.olatech.ai\n"
            f"邮箱：{email}\n密码：{password}\n\n"
            "登录后请在 Account 页面修改密码。浏览器 Live 已部署；"
            "飞书/Lark 集成还需在控制台连接。"
        )
        sent = request(
            f"{api}/im/v1/messages?receive_id_type=open_id",
            token=token,
            body={
                "receive_id": recipient["open_id"],
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
                "uuid": str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"larry-mem0-bootstrap-20261003:{org}:{recipient['open_id']}",
                    )
                ),
            },
        )
        message_id = sent.get("data", {}).get("message_id")
        if not message_id:
            raise DeliveryError(f"{org}: message API returned no receipt")
        print(json.dumps({"org": org, "sent_message_id": message_id}), flush=True)
        received = request(f"{api}/im/v1/messages/{message_id}", token=token)
        items = received.get("data", {}).get("items", [])
        if len(items) != 1 or items[0].get("deleted"):
            raise DeliveryError(f"{org}: message receipt could not be read back")
        content = json.loads(items[0].get("body", {}).get("content", "{}"))
        if content.get("text") != text:
            raise DeliveryError(f"{org}: delivered message content did not match")
        print(
            json.dumps(
                {
                    "org": org,
                    "verified_message_id": message_id,
                    "private_recipient": recipient["open_id"],
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:  # noqa: BLE001
        # Only errors authored here are safe to print; external exceptions may carry secrets.
        print(
            f"Credential delivery failed: {exc if isinstance(exc, DeliveryError) else type(exc).__name__}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
