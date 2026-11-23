"""Self-serve registration: landing-page signup → ops-channel approval → deploy → email (#160).

The landing page (stevin-landing functions/api) stores requests and renders customer
email. This loop polls it outbound every POLL_S and:

  - publishes the taken-slug list, so the form's live subdomain check knows the fleet;
  - delivers queued email over SMTP and acknowledges each send;
  - posts a review card to the ops chat for every verified request;
  - on Approve: pre-checks (slug, Postgres budget, busy, image), claims the request with
    a compare-and-swap, then runs the ordinary deploy flow with the customer's email as
    admin — no password DM, the owner signs in by emailed code or Google;
  - after a deploy, confirms /readyz AND a sign-in-able owner row before marking the
    request ready, which is what queues the welcome email;
  - reconciles requests whose flow is not running here (bot restart, a manual
    `retry <org>`), and daily purges old requests and emails idle orgs' owners.

The store is the source of truth, not this process: cards carry the request id, every
transition is a compare-and-swap, so a restart, a stale card, a double tap or a second
bot process cannot deploy twice or send two welcome emails.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from . import cards, fleet_status, gitops, images, orggen, pgquery, slack_render
from .config import Config
from .mailer import MailError, Mailer
from .signup_api import SignupApi, SignupApiError
from .state import PendingAction, RunState

log = logging.getLogger("fleetbot.signups")

POLL_S = 15
SLUG_SYNC_S = 60
RECONCILE_S = 60
DAILY_S = 24 * 3600
FIRST_DAILY_DELAY_S = 10 * 60
IDLE_DAYS = 30                        # team decision 2026-11-02 (was 60)
STUCK_PROVISIONING_S = 30 * 60        # approved, not running here, no healthy org
POLL_ALERT_AFTER = 20                 # ≈5 min of failed polls before telling ops
MAX_SEND_ATTEMPTS = 8                 # mirrors the landing page's outbox cap
ACTIVE = ("provisioning", "failed")


def _parse(stamp: str | None) -> datetime | None:
    return datetime.fromisoformat(stamp) if stamp else None


class SignupFlow:
    def __init__(self, cfg: Config, channel: Any, state: RunState, deploy_flow: Any,
                 api: SignupApi, mailer: Mailer, *, clock=time.time) -> None:
        self.cfg = cfg
        self.channel = channel
        self.state = state
        self.deploy_flow = deploy_flow
        self.api = api
        self.mailer = mailer
        self.clock = clock
        self.rows: dict[str, dict[str, Any]] = {}
        self.running: set[str] = set()          # signup ids this process is deploying
        self._card_ids: dict[str, str] = {}     # posted but not yet recorded (retry the record)
        self._mail_alerted: set[str] = set()
        self._legacy_listed = False             # the one-time inventory after the move
        self._poll_failures = 0
        now = clock()
        self._last = {"slugs": 0.0, "reconcile": 0.0,
                      "daily": now - DAILY_S + FIRST_DAILY_DELAY_S}
        deploy_flow.signup_hooks = self

    # ------------------------------------------------------------------ loop

    async def run(self) -> None:
        log.info("signup loop on: %s", self.cfg.signup_api_url)
        while True:
            try:
                await self.tick()
                if self._poll_failures >= POLL_ALERT_AFTER:
                    await self._ops("✅ signup store reachable again.")
                self._poll_failures = 0
            except Exception as exc:  # the loop must outlive any one bad tick
                self._poll_failures += 1
                log.error("signup tick failed (%d): %s: %s", self._poll_failures,
                          type(exc).__name__, exc)
                if self._poll_failures == POLL_ALERT_AFTER:
                    await self._ops(f"⚠️ signup store unreachable for ~{POLL_ALERT_AFTER * POLL_S // 60} min "
                                    f"— new requests and customer email are waiting. Last error: "
                                    f"{type(exc).__name__}: {str(exc)[:200]}")
            await asyncio.sleep(POLL_S)

    async def tick(self) -> None:
        now = self.clock()
        if now - self._last["slugs"] >= SLUG_SYNC_S:
            await self.sync_slugs()
            self._last["slugs"] = now
        work = await self.api.work()
        self.rows = {row["id"]: row for row in work.get("signups", [])}
        await self.send_mail(work.get("outbox", []))
        await self.close_expired(work.get("expired_cards", []))
        await self.list_legacy_cards()
        await self.post_new_cards()
        if now - self._last["reconcile"] >= RECONCILE_S:
            await self.reconcile()
            self._last["reconcile"] = now
        if now - self._last["daily"] >= DAILY_S:
            self._last["daily"] = now
            await self.daily()

    async def _ops(self, text: str) -> None:
        await self.channel.send(self.cfg.ops_chat_id, text)

    # ------------------------------------------------------------------ slugs + mail

    async def sync_slugs(self) -> None:
        orgs = gitops.list_orgs(self.cfg.repo_dir)
        slugs = ([{"slug": o, "reason": "org"} for o in orgs]
                 + [{"slug": r, "reason": "reserved"} for r in sorted(orggen.RESERVED)
                    if r not in orgs])
        result = await self.api.put_slugs(slugs)
        if not result.ok:
            log.warning("slug sync refused: %s %s", result.status, result.body)

    async def send_mail(self, outbox: list[dict[str, Any]]) -> None:
        for item in outbox:
            try:
                await self.mailer.send(to=item["to"], subject=item["subject"],
                                       text=item["text"], html=item["html"])
            except MailError as exc:
                log.warning("mail %s (%s) failed: %s", item["id"], item.get("kind"), exc)
                await self.api.ack(item["id"], False, str(exc))
                if item.get("attempts", 0) + 1 >= MAX_SEND_ATTEMPTS and item["id"] not in self._mail_alerted:
                    self._mail_alerted.add(item["id"])
                    await self._ops(f"⚠️ gave up sending a `{item.get('kind')}` email to "
                                    f"{cards.md_escape(item['to'])} after {MAX_SEND_ATTEMPTS} tries: "
                                    f"{str(exc)[:200]}")
                continue
            await self.api.ack(item["id"], True)

    # ------------------------------------------------------------------ cards

    def _capacity(self, slug: str) -> tuple[str, str]:
        """(capacity line, problem) for a review card."""
        count = len(gitops.list_orgs(self.cfg.repo_dir))
        problem = ""
        try:
            orggen.validate_slug(slug, self.cfg.repo_dir)
        except orggen.OrgGenError as exc:
            problem = f"subdomain: {exc}. Approve with another: `signup approve <id> <slug>`."
        try:
            orggen.check_pg_budget(self.cfg.repo_dir, slug)
            line = f"{count} orgs · Postgres budget fits one more"
        except orggen.OrgGenError as exc:
            line = f"{count} orgs · ❌ {exc}"
        return line, problem

    def _review_card(self, row: dict[str, Any], extra_problem: str = "") -> dict[str, Any]:
        capacity, problem = self._capacity(row["slug_requested"])
        problem = " ".join(filter(None, [extra_problem, problem]))
        return cards.signup_review(
            row=row, console=gitops.org_url(self.cfg.repo_dir, row["slug_requested"]),
            capacity=capacity, problem=problem)

    async def post_new_cards(self) -> None:
        for sid, row in self.rows.items():
            if row["status"] != "verified" or row.get("card_posted_at"):
                continue
            message_id = self._card_ids.get(sid)
            if message_id is None:
                message_id = await self.channel.send_card(self.cfg.ops_chat_id, self._review_card(row))
                if not message_id:
                    continue  # send failed; the next tick tries again
                self._card_ids[sid] = message_id
            result = await self.api.transition(sid, "card_posted", message_id=message_id)
            if result.ok or result.status in (400, 404, 409):
                self._card_ids.pop(sid, None)
            if result.conflict:
                # Another process recorded its card first — retire ours.
                await self.channel.update_card(message_id, cards.signup_closed(
                    sid=sid, title="Duplicate card", status="Handled on another card."))

    def legacy_cards(self) -> list[dict[str, Any]]:
        """Requests still awaiting review whose card is not in this workspace — posted
        to the previous chat before the move to Slack."""
        return [row for row in self.rows.values()
                if row["status"] == "verified" and row.get("card_posted_at")
                and not self._our_card(row.get("card_message_id"))]

    def _our_card(self, message_id: str | None) -> bool:
        ref = slack_render.decode_ref(message_id)
        return ref is not None and ref[0] == getattr(self.cfg, "slack_team_id", ref[0])

    async def list_legacy_cards(self) -> None:
        """Once per process: name the reviews that have no card here, so an operator
        can decide them by id. Nothing is reposted or reset — the request keeps its
        timestamps and its 48h expiry, and is decided exactly once by the store."""
        if self._legacy_listed:
            return
        legacy = self.legacy_cards()
        if legacy:
            lines = [f"📋 **{len(legacy)} signup review(s) have no card in this channel** "
                     "(posted before the move to Slack). Decide each by id — "
                     "`signup approve <id>` or `signup reject <id>`:"]
            lines += [f"`{r['id'][:8]}` · `{r['slug_requested']}` · "
                      f"{cards.md_escape(r['company'], 60)}" for r in legacy]
            if await self.channel.send(self.cfg.ops_chat_id, "\n".join(lines)) is None:
                return  # not delivered; the next tick tries again
        self._legacy_listed = True

    async def close_expired(self, expired: list[dict[str, Any]]) -> None:
        for item in expired:
            if self._our_card(item.get("card_message_id")):
                await self.channel.update_card(item["card_message_id"], cards.signup_closed(
                    sid=item["id"], title="⌛ Signup expired",
                    status=f"Not reviewed within 48h. To review it again: "
                           f"`signup reopen {item['id']}`"))

    # ------------------------------------------------------------------ decisions

    async def refresh(self) -> None:
        """Re-read the open requests (a decision must not act on a 15s-old cache)."""
        try:
            work = await self.api.work()
            self.rows = {row["id"]: row for row in work.get("signups", [])}
        except SignupApiError as exc:
            log.warning("fresh read failed, using cache: %s", exc)

    async def _fresh_row(self, sid: str) -> dict[str, Any] | None:
        await self.refresh()
        return self.rows.get(sid)

    def find(self, prefix: str) -> list[str]:
        prefix = prefix.lower()
        return [sid for sid in self.rows if sid.startswith(prefix)] if len(prefix) >= 6 else []

    async def approve(self, sid: str, operator: str, *, slug: str | None = None,
                      message_id: str | None = None) -> None:
        if message_id:
            # Answer the tap at once. The checks below (git refresh, GHCR, image pull) take
            # tens of seconds; a card that sits unchanged that long reads as broken.
            await self.channel.update_card(message_id, cards.signup_closed(
                sid=sid, title="⏳ Checking before onboarding…",
                status=f"{cards.mention(operator)} approved. Checking the subdomain, Postgres "
                       f"capacity and the image — this card updates when that is done."))
        row = await self._fresh_row(sid)
        if row is None or row["status"] != "verified":
            status = row["status"] if row else "unknown or no longer open"
            await self._ops(f"❌ signup `{sid[:8]}` is not awaiting review ({status}).")
            if message_id:
                await self.channel.update_card(message_id, cards.signup_closed(
                    sid=sid, title="Not awaiting review", status=f"Status: {status}."))
            return
        slug = (slug or row["slug_requested"]).strip().lower()
        company = row["company"]

        # Pre-checks: a failure leaves the request verified and its card tappable.
        if not self.state.busy_orgs:
            # Only refresh with nothing in flight: refresh does `git clean orgs`, which
            # would remove a concurrent onboarding's not-yet-committed org dir.
            await gitops.refresh(self.cfg)
        try:
            if not orggen.NEW_ORG_SLUG_RE.fullmatch(slug):
                raise orggen.OrgGenError(f"invalid slug `{slug}`")
            orggen.validate_slug(slug, self.cfg.repo_dir)
            orggen.check_pg_budget(self.cfg.repo_dir, slug)
            if self.state.is_busy(slug):
                raise orggen.OrgGenError(f"a flow for `{slug}` is already in flight")
            image = await images.latest_main_tag(self.cfg)
            await images.verify_pullable(self.cfg, image)
        except (orggen.OrgGenError, images.ImageError) as exc:
            await self._ops(f"❌ can't approve {cards.md_escape(company)} yet: {exc}")
            if message_id:  # put the buttons back, with the reason on the card
                await self.channel.update_card(message_id, self._review_card(
                    row, extra_problem=f"Approve failed: {cards.md_escape(str(exc), 200)}."))
            return

        result = await self.api.transition(sid, "approve", operator=operator, slug=slug)
        if not result.ok:
            reason = (f"already {result.body.get('status')}" if result.conflict
                      else f"{result.status} {result.body.get('error')}")
            await self._ops(f"❌ approve {cards.md_escape(company)}: {reason}")
            if message_id:
                await self.channel.update_card(message_id, cards.signup_closed(
                    sid=sid, title="Not approved", status=f"{reason}."))
            return

        self.state.busy_orgs.add(slug)
        self.running.add(sid)
        if message_id:
            await self.channel.update_card(message_id, cards.signup_decided(
                company=company, approved=True,
                status=f"Approved by {cards.mention(operator)} → `{slug}` · onboarding below. "
                       f"The customer is emailed when it is live."))
        try:
            await self.deploy_flow.execute(PendingAction(
                kind="deploy",
                params={"org": slug, "admin_email": row["email"], "github_repo": "",
                        "image": image, "chat_id": self.cfg.ops_chat_id, "signup_id": sid},
                requester_id=operator,
                holds_busy=True,
            ))
        finally:
            self.running.discard(sid)

    async def reject(self, sid: str, operator: str, *, message_id: str | None = None) -> None:
        if message_id:  # answer the tap at once, as approve does
            await self.channel.update_card(message_id, cards.signup_closed(
                sid=sid, title="⏳ Rejecting…", status=f"{cards.mention(operator)} rejected."))
        row = await self._fresh_row(sid)
        result = await self.api.transition(sid, "reject", operator=operator)
        company = cards.md_escape(row["company"]) if row else sid[:8]
        if not result.ok:
            reason = (f"already {result.body.get('status')}" if result.conflict
                      else f"{result.status} {result.body.get('error')}")
            await self._ops(f"❌ reject {company}: {reason}")
            if message_id:
                await self.channel.update_card(message_id, cards.signup_closed(
                    sid=sid, title="Not rejected", status=f"{reason}."))
            return
        if message_id:
            await self.channel.update_card(message_id, cards.signup_decided(
                company=row["company"] if row else sid[:8], approved=False,
                status=f"Rejected by {cards.mention(operator)}. A polite decline email is queued."))
        else:
            await self._ops(f"Rejected {company}; decline email queued.")

    async def reopen(self, sid: str) -> None:
        result = await self.api.transition(sid, "reopen")
        if result.ok:
            await self._ops(f"Reopened `{sid[:8]}` — a fresh review card follows.")
        else:
            await self._ops(f"❌ reopen `{sid[:8]}`: {result.body.get('error')} "
                            f"({result.body.get('status', '')})")

    # ------------------------------------------------------------------ deploy hooks

    def is_signup_org(self, org: str) -> bool:
        return any(r.get("slug_final") == org for r in self.rows.values())

    async def deploy_finished(self, sid: str, org: str, ok: bool, error: str = "") -> None:
        """DeployFlow's hook for a deploy this loop started."""
        row = self.rows.get(sid, {"id": sid, "company": org, "email": ""})
        if not ok:
            await self.api.transition(sid, "failed", error=error or "provisioning failed")
            await self._ops(f"⚠️ signup {cards.md_escape(row['company'])} (`{org}`) did not come up: "
                            f"{error[:300]}. The customer has not been emailed. Fix it, then "
                            f"`retry {org}` — they get their welcome email once it is healthy.")
            return
        await self.finish(sid, org, row.get("email") or (await self._fresh_row(sid) or {}).get("email", ""))

    async def retry_finished(self, org: str) -> None:
        """A `retry <org>` succeeded: finish the signup now rather than at the next reconcile."""
        for sid, row in self.rows.items():
            if row.get("slug_final") == org and row["status"] in ACTIVE:
                await self.finish(sid, org, row["email"])

    async def finish(self, sid: str, org: str, email: str) -> bool:
        """Healthy + owner present → ready (queues the welcome email). Returns True when
        the request is now active. Not healthy yet → leave it for reconcile. Owner
        missing → failed, loudly: the welcome email would point at an account that
        does not exist."""
        url = gitops.org_url(self.cfg.repo_dir, org)
        if not self.cfg.dry_run and not await fleet_status.readyz_ok(url):
            return False
        try:
            owner = self.cfg.dry_run or await pgquery.owner_exists(self.cfg, org, email)
        except pgquery.PgQueryError as exc:
            log.warning("owner check for %s failed: %s", org, exc)
            return False
        row = self.rows.get(sid, {})
        if not owner:
            result = await self.api.transition(sid, "failed", error="owner account missing")
            if result.ok:
                await self._ops(f"⚠️ `{org}` is up but has no owner account for "
                                f"{cards.md_escape(email)} (add-admin failed?). Customer not emailed. "
                                f"`retry {org}` re-runs add-admin.")
            return False
        result = await self.api.transition(sid, "ready", org_url=url)
        if result.ok:
            await self._ops(f"✅ {cards.md_escape(row.get('company', org))} is live at {cards.link(url)} — "
                            f"welcome email queued to {cards.md_escape(email)}.")
            return True
        return False

    # ------------------------------------------------------------------ reconcile + daily

    async def reconcile(self) -> None:
        orgs = set(gitops.list_orgs(self.cfg.repo_dir))
        now = datetime.now(timezone.utc)
        for sid, row in list(self.rows.items()):
            org = row.get("slug_final")
            if row["status"] not in ACTIVE or not org or sid in self.running or self.state.is_busy(org):
                continue
            if org in orgs and await self.finish(sid, org, row["email"]):
                continue
            decided = _parse(row.get("decided_at"))
            if (row["status"] == "provisioning" and decided
                    and (now - decided).total_seconds() > STUCK_PROVISIONING_S):
                result = await self.api.transition(
                    sid, "failed", error="not healthy 30 min after approval (bot restart?)")
                if result.ok:
                    await self._ops(f"⚠️ signup {cards.md_escape(row['company'])} (`{org}`) is still not "
                                    f"healthy 30 min after approval and no flow is running. "
                                    f"Check `status {org}`, then `retry {org}`.")

    async def daily(self) -> None:
        try:
            await self.api.purge()
        except SignupApiError as exc:
            log.warning("purge failed: %s", exc)
        await self.idle_check()

    async def idle_check(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        for sid, row in self.rows.items():
            org = row.get("slug_final")
            if row["status"] != "active" or not org:
                continue
            try:
                last = None if self.cfg.dry_run else await pgquery.last_activity(self.cfg, org)
            except pgquery.PgQueryError as exc:
                log.warning("idle check %s: %s", org, exc)
                continue
            start = _parse(row.get("welcome_sent_at")) or _parse(row.get("decided_at")) or now
            seen = max(filter(None, [last, start]))
            notified = _parse(row.get("idle_notified_at"))
            if notified:
                if last and last > notified:
                    await self.api.transition(sid, "active_again")
                continue
            days = (now - seen).days
            if days >= IDLE_DAYS:
                result = await self.api.transition(sid, "idle", days=days)
                if result.ok:
                    await self._ops(f"💤 {cards.md_escape(row['company'])} (`{org}`) idle {days} days — "
                                    f"owner {cards.md_escape(row['email'])} emailed. Nothing is deleted.")

    # ------------------------------------------------------------------ commands

    def summary(self) -> str:
        open_rows = [r for r in self.rows.values() if r["status"] != "active"]
        if not open_rows:
            return "No open signup requests."
        lines = ["**Open signups**"]
        for r in open_rows:
            slug = r.get("slug_final") or r["slug_requested"]
            extra = f" — {cards.md_escape(r['last_error'], 120)}" if r.get("last_error") else ""
            if r in self.legacy_cards():
                extra += " — no card in this channel, decide by id"
            lines.append(f"`{r['id'][:8]}` {r['status']} · `{slug}` · "
                         f"{cards.md_escape(r['company'], 60)}{extra}")
        return "\n".join(lines)
