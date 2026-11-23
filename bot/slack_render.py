"""Block Kit rendering and Slack text handling — the only module that knows Slack's wire
formats. cards.py describes WHAT to show; this turns it into blocks plus a text fallback,
escapes everything Slack would otherwise interpret, and keeps each message inside
Slack's size limits.

Also here, because they are the same kind of knowledge: the message reference the flows
carry around (workspace + channel + ts in one opaque string) and the cleanup of inbound
text (the bot's leading mention, Slack-formatted emails and links).
"""
from __future__ import annotations

import html
import json
import re
from typing import Any

from .cards import MENTION_MARK

SECTION_LIMIT = 2900      # Slack caps a section's text at 3000 characters
MAX_BLOCKS = 45           # Slack caps a message at 50 blocks
FALLBACK_LIMIT = 300
_TONE_MARK = {"green": "🟢", "orange": "🟠", "red": "🔴", "blue": "🔵", "grey": "⚪"}
_FENCE = "`" * 3
# Slack mrkdwn has no escape character: a customer's formatting characters are swapped
# for look-alikes that format nothing.
_INERT = {"*": "∗", "~": "∼", "`": "'"}
_TOKEN = re.compile(
    r"\\(.)|(`[^`\n]+`)|(\*\*)|" + MENTION_MARK + r"@([UW][A-Z0-9]+)" + MENTION_MARK
    + r"|([&<>])", re.S)


def _escape(text: str) -> str:
    """The three characters Slack treats as control characters in any text."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _inline(text: str) -> str:
    def swap(m: re.Match[str]) -> str:
        escaped, code, bold, user, control = m.groups()
        if escaped is not None:
            return _escape(_INERT.get(escaped, escaped))
        if code is not None:
            return _escape(code)
        if bold is not None:
            return "*"
        if user is not None:
            return f"<@{user}>"
        return _escape(control)

    return _TOKEN.sub(swap, text).replace(MENTION_MARK, "")


def to_mrkdwn(text: str) -> str:
    """The cards dialect → Slack mrkdwn. Fenced blocks are escaped and otherwise left
    alone; everything else is escaped, then `**bold**` and mentions are translated."""
    parts = str(text).split(_FENCE)
    out = []
    for i, part in enumerate(parts):
        fenced = i % 2 == 1 and i < len(parts) - 1
        out.append(_escape(part.replace(MENTION_MARK, "")) if fenced else _inline(part))
    return _FENCE.join(out)


def _chunks(text: str, limit: int = SECTION_LIMIT) -> list[str]:
    """Split mrkdwn at line ends into pieces a section accepts, re-opening a fenced
    block that a split falls inside."""
    if len(text) <= limit:
        return [text] if text.strip() else []
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    in_fence = False
    room = limit - 2 * (len(_FENCE) + 1)

    def flush() -> None:
        nonlocal current, size
        body = "\n".join(current)
        if body.strip(" \n`"):
            chunks.append(body + (f"\n{_FENCE}" if in_fence else ""))
        current = [_FENCE] if in_fence else []
        size = len(_FENCE) + 1 if in_fence else 0

    for line in text.split("\n"):
        pieces = [line[i:i + room] for i in range(0, len(line), room)] or [""]
        for piece in pieces:
            if size + len(piece) + 1 > room and current:
                flush()
            current.append(piece)
            size += len(piece) + 1
        if line.count(_FENCE) % 2:
            in_fence = not in_fence
    in_fence = False
    flush()
    return chunks


def _sections(mrkdwn: str) -> list[dict[str, Any]]:
    return [{"type": "section", "text": {"type": "mrkdwn", "text": chunk}}
            for chunk in _chunks(mrkdwn)]


def _cell(value: Any) -> str:
    return re.sub(r"[`*]", "", str(value)).replace("\n", " ")


def _table(headers: list[str], rows: list[list[str]]) -> str:
    grid = [[_cell(c) for c in row] for row in [headers, *rows]]
    widths = [max(len(row[i]) for row in grid if i < len(row))
              for i in range(max(len(row) for row in grid))]
    lines = ["  ".join(c.ljust(widths[i]) for i, c in enumerate(row)).rstrip()
             for row in grid]
    return "\n".join(lines).replace(_FENCE, "---")


def _button(index: int, button: dict[str, Any]) -> dict[str, Any]:
    action = button["action"]
    out: dict[str, Any] = {
        "type": "button",
        "text": {"type": "plain_text", "text": str(button["label"])[:75]},
        "action_id": f"fb_{action.get('decision', 'tap')}_{index}",
        "value": json.dumps(action, separators=(",", ":")),
    }
    if button.get("style") in ("primary", "danger"):
        out["style"] = button["style"]
    return out


def _title(card: dict[str, Any]) -> str:
    title = str(card.get("title") or "").strip()
    if title and title[0].isascii():  # no status emoji of its own: show the tone
        title = f"{_TONE_MARK.get(card.get('tone', ''), '')} {title}".strip()
    return title


def render_card(card: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """A cards.py card → (blocks, text fallback)."""
    blocks: list[dict[str, Any]] = []
    title = _title(card)
    if title:
        blocks.append({"type": "header",
                       "text": {"type": "plain_text", "text": title[:150], "emoji": True}})
    summary = ""
    for el in card.get("elements", []):
        kind = el["type"]
        if kind == "markdown":
            summary = summary or el["text"]
            blocks += _sections(to_mrkdwn(el["text"]))
        elif kind == "code":
            fenced = f"{_FENCE}\n{str(el['text']).replace(_FENCE, '---')}\n{_FENCE}"
            blocks += _sections(to_mrkdwn(fenced))
        elif kind == "table":
            blocks += _sections(
                f"{_FENCE}\n{_escape(_table(el['headers'], el['rows']))}\n{_FENCE}")
        elif kind == "divider":
            blocks.append({"type": "divider"})
        elif kind == "note":
            items = [to_mrkdwn(i)[:1900] for i in el["items"] if str(i).strip()][:10]
            if items:
                blocks.append({"type": "context", "elements": [
                    {"type": "mrkdwn", "text": i} for i in items]})
        elif kind == "buttons":
            blocks.append({"type": "actions", "elements": [
                _button(i, b) for i, b in enumerate(el["buttons"])]})
    if len(blocks) > MAX_BLOCKS:
        # Keep the head (what it is) and the tail (how it ended, and any buttons).
        blocks = blocks[:MAX_BLOCKS - 11] + [{"type": "context", "elements": [
            {"type": "mrkdwn", "text": "… middle of a long report omitted …"}]}] + blocks[-10:]
    first_line = to_mrkdwn(summary.split(_FENCE)[0].strip().split("\n")[0])
    fallback = " — ".join(filter(None, [_escape(title), first_line]))[:FALLBACK_LIMIT]
    return blocks, fallback or "fleet bot"


def render_text(text: str) -> tuple[list[dict[str, Any]], str]:
    """A plain message → (blocks, text fallback)."""
    mrkdwn = to_mrkdwn(text)
    blocks = _sections(mrkdwn)[:MAX_BLOCKS]
    return blocks, mrkdwn[:FALLBACK_LIMIT] or "fleet bot"


# ------------------------------------------------------------- message references
# One opaque string per posted message, so a flow can update it in place later. The
# signup store keeps these for review cards and accepts only 1-100 characters of
# [A-Za-z0-9_-]: a dotted Slack timestamp or JSON would be refused.

_REF_RE = re.compile(r"s1_([A-Z0-9]+)_([A-Z0-9]+)_(\d+)-(\d+)")


def encode_ref(team_id: str, channel_id: str, ts: str) -> str:
    return f"s1_{team_id}_{channel_id}_{ts.replace('.', '-')}"


def decode_ref(ref: str | None) -> tuple[str, str, str] | None:
    """(team, channel, ts), or None for anything that is not one of ours — a Feishu
    message id from before the move, for instance."""
    m = _REF_RE.fullmatch(ref or "")
    return (m[1], m[2], f"{m[3]}.{m[4]}") if m else None


# ------------------------------------------------------------- inbound text

_LINK_RE = re.compile(r"<(?:mailto:|tel:)?([^<>|\s]+)(?:\|([^<>]*))?>")


def _unlink(m: re.Match[str]) -> str:
    target, label = m[1], m[2]
    if target[0] in "@#!":  # user, channel and special mentions stay as Slack sent them
        return m[0]
    return label or target


def normalize_inbound(text: str, bot_user_id: str = "") -> tuple[str, bool]:
    """What the operator typed → (plain command text, whether it led with the bot's
    mention). Only that one leading mention is removed; Slack's link and email markup
    is unwrapped to what was typed, and its entity escapes are undone."""
    text = (text or "").strip()
    mentioned = False
    if bot_user_id:
        lead = re.match(rf"<@{re.escape(bot_user_id)}(?:\|[^>]*)?>[\s:,]*", text)
        if lead:
            mentioned, text = True, text[lead.end():]
    text = _LINK_RE.sub(_unlink, text)
    return html.unescape(text).replace("\u00a0", " ").strip(), mentioned
