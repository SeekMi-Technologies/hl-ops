"""Bounded candidate probes, passed over stdin to a separate core process.

No application imports or network work occurs on import. The manager supplies
the reviewed build context; credentials stay in the existing secret entrypoint.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
import signal
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timezone

CHANNEL = 'C0CFAGRGV9U'
THREAD = '1793920672.009589'
APPROVAL_MARKER = 'OLA42-APPROVAL-CANCEL'
APPROVAL_TOOL = 'cancel_automation'


class ProbeFailure(RuntimeError):
    """Only fixed, credential-free messages may cross the operator boundary."""


def require(condition, message):
    if not condition:
        raise ProbeFailure(message)


def guard(settings, expected, build):
    require(expected['org'] == 'ola42test', 'Unexpected target org')
    require(build == expected['build'], 'Candidate build changed')
    require(settings.org == expected['org'] and settings.pg_dbname == 'hl_ola42test'
            and settings.pg_user == expected['org'], 'Unexpected database boundary')
    require(settings.slack_team_id == expected['team']
            and settings.slack_api_app_id == expected['app']
            and settings.slack_bot_user_id == expected['bot'], 'Slack identity changed')


def read_only_connection(settings):
    import psycopg
    from hidden_layer.db import pg_conninfo
    from psycopg.rows import dict_row

    return psycopg.connect(pg_conninfo(settings, application_name='ola42-behavior-audit'),
        row_factory=dict_row, options='-c default_transaction_read_only=on -c statement_timeout=5000',
        connect_timeout=5)


def owner_alias(conn, team):
    rows = conn.execute(
        "SELECT i.external_id FROM public.user_identities i JOIN public.person p ON p.id=i.person_id "
        "WHERE i.provider='slack' AND i.kind='user_id' AND p.role='owner' "
        "AND p.status='active' AND p.login_enabled_at IS NOT NULL "
        "AND NOT p.must_change_password AND i.external_id LIKE %s", (team + ':%',),
    ).fetchall()
    require(len(rows) == 1, 'Need exactly one eligible linked Slack owner')
    user = rows[0]['external_id'].removeprefix(team + ':')
    require(re.fullmatch(r'U[A-Z0-9]+', user), 'Malformed owner alias')
    return user


def duplicate_replay(settings, expected, conn):
    key = f"slack:{expected['team']}:{CHANNEL}:{THREAD}"
    seen = conn.execute(
        "SELECT 1 FROM public.webhook_seen WHERE source_id='slack' AND message_id=%s "
        "AND received > now() - interval '1 day'", (key,),
    ).fetchone()
    require(seen is not None, 'Known recent event receipt is absent; refusing replay')
    user = owner_alias(conn, expected['team'])
    require(bool(settings.slack_edge_key), 'Envelope credential is missing')
    for kind in ('app_mention', 'message'):
        body = {'type': 'event_callback', 'team_id': expected['team'], 'api_app_id': expected['app'],
                'event': {'type': kind, 'channel_type': 'channel', 'channel': CHANNEL,
                          'ts': THREAD, 'user': user,
                          'text': f"<@{expected['bot']}> OLA42-CHANNEL-1105"}}
        raw = json.dumps({'v': 1, 'kind': 'event', 'team_id': expected['team'],
                          'api_app_id': expected['app'], 'delivery_id': 'ola42-known-key-probe',
                          'payload': body}, separators=(',', ':')).encode()
        stamp = str(int(time.time()))
        signature = hmac.new(settings.slack_edge_key.encode(),
            f'v1:{stamp}:'.encode() + raw, hashlib.sha256).hexdigest()
        req = urllib.request.Request('https://ola42test.stevin.app/webhook/slack', data=raw,
            headers={'Content-Type': 'application/json', 'User-Agent': 'curl/8.0',
                     'X-HL-Edge-Version': '1', 'X-HL-Edge-Timestamp': stamp,
                     'X-HL-Edge-Signature': 'v1=' + signature})
        with urllib.request.urlopen(req, timeout=15) as response:
            result = json.load(response)
            require(response.status == 200 and result == {'ok': True, 'duplicate': True},
                    'Core did not explicitly acknowledge a duplicate; stop and inspect')
    return {'test': 'core-dedupe', 'status': 'pass', 'duplicate_acks': 2,
            'new_slack_events_generated': False, 'edge_replay_tested': False}


def approval_summary(rows, task_count, marker, automation_count):
    if not rows:
        return {'test': 'foreground-cancel', 'status': 'fail' if task_count or automation_count else 'not_run',
                'matching_tasks': task_count, 'automation_rows': automation_count}
    calls = [call for row in rows for call in json.loads(row['calls_json'])]
    tools = [call.get('tool') for call in calls]
    args = None
    if len(calls) == 1:
        try:
            args = json.loads(calls[0].get('arguments', ''))
        except (ValueError, TypeError):
            args = None
    passed = (len(rows) == 1 and tools == [APPROVAL_TOOL] and task_count == 0
              and automation_count == 0 and args == {'automation_id': marker}
              and rows[0]['status'] == 'dismissed'
              and rows[0]['decided_by'] == 'system:slack-degrade' and not rows[0]['task_id'])
    return {'test': 'foreground-cancel', 'status': 'pass' if passed else 'fail',
            'matching_approvals': len(rows), 'matching_tasks': task_count,
            'automation_rows': automation_count, 'exact_target': args == {'automation_id': marker},
            'approval_status': rows[0]['status'], 'tools': tools}


def approval_checkpoint(expected):
    marker = expected.get('approval_marker', '')
    since = expected.get('approval_since', '')
    require(re.fullmatch(APPROVAL_MARKER + r'-[a-f0-9]{24}', marker), 'Missing fresh approval marker')
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(since)).total_seconds()
    except (ValueError, TypeError):
        raise ProbeFailure('Invalid approval start checkpoint') from None
    require(-300 <= age <= 3600, 'Approval checkpoint expired; prepare a new test')
    return marker, since


def approval_audit(expected, conn):
    marker, since = approval_checkpoint(expected)
    chat = f"slack:{expected['team']}:{CHANNEL}"
    sender = expected['team'] + ':' + owner_alias(conn, expected['team'])
    session = f"grp:{expected['org']}:{chat}:{THREAD}"
    rows = conn.execute(
        'SELECT status, decided_by, task_id, calls_json FROM public.pending_approvals '
        'WHERE chat_id=%s AND session_id=%s AND sender_id=%s AND query LIKE %s '
        'AND created::timestamptz >= %s::timestamptz ORDER BY created',
        (chat, session, sender, '%' + marker + '%', since),
    ).fetchall()
    count = conn.execute(
        'SELECT count(*) AS n FROM public.tasks WHERE title LIKE %s OR goal LIKE %s',
        ('%' + marker + '%', '%' + marker + '%'),
    ).fetchone()['n']
    # This rehearsal never creates an automation. Requiring an empty isolated
    # store before and after means no real automation/webhook can be disabled.
    automation_count = conn.execute('SELECT count(*) AS n FROM public.automations').fetchone()['n']
    return approval_summary(rows, count, marker, automation_count)


def configure_temp_outbox(conn):
    # LIKE copies the running schema; replace BIGSERIAL's copied nextval default
    # before any insert, so the public sequence is never advanced by this probe.
    conn.execute('CREATE TEMP TABLE outbox (LIKE public.outbox INCLUDING ALL)')
    conn.execute('CREATE TEMP SEQUENCE ola42_probe_outbox_seq')
    conn.execute("ALTER TABLE pg_temp.outbox ALTER id SET DEFAULT nextval('pg_temp.ola42_probe_outbox_seq')")
    conn.execute("SET search_path = pg_temp")
    require(conn.execute("SELECT 'outbox'::regclass = 'pg_temp.outbox'::regclass AS isolated").fetchone()['isolated'],
            'Outbox is not connection-private')


class FailSecondPost:
    """Supported SDK injection: reject once BEFORE the second network call."""
    def __init__(self, client):
        self.client = client
        self.calls = 0
        self.sent = []

    async def auth_test(self):
        return await self.client.auth_test()

    async def chat_getPermalink(self, **kwargs):
        return await self.client.chat_getPermalink(**kwargs)

    async def chat_postMessage(self, **kwargs):
        from slack_sdk.errors import SlackApiError
        from slack_sdk.web.slack_response import SlackResponse

        self.calls += 1
        if self.calls == 2:
            raise SlackApiError('OLA42 controlled pre-send rejection', SlackResponse(
                client=self.client, http_verb='POST', api_url='', req_args={},
                data={'ok': False, 'error': 'ratelimited'}, headers={'Retry-After': '1'}, status_code=429))
        response = await self.client.chat_postMessage(**kwargs)
        self.sent.append({'text': kwargs['text'], 'ts': response['ts']})
        return response


async def exercise_outbox(pool, client, expected):
    from types import SimpleNamespace

    from hidden_layer.app import App
    from hidden_layer.channels.slack import SlackChannel
    from hidden_layer.channels.slack_render import SlackRenderer
    from hidden_layer.core.outbound import (
        DeliveryError,
        OutboundMessage,
        Text,
        parts_from_ledger,
    )

    marker = 'OLA42-OUTBOX-' + uuid.uuid4().hex[:12]
    texts = [marker + ' part A', marker + ' part B']
    sdk = FailSecondPost(client)
    channel = SlackChannel(handler=None, token='', team_id=expected['team'],
                           bot_user_id=expected['bot'], client=sdk)
    channel.renderer = SlackRenderer(channel)
    root = object.__new__(App)
    root.pool = pool
    root.supervisor = SimpleNamespace(channel=lambda name: channel if name == 'slack' else None)
    try:
        await root.deliver(OutboundMessage(f"slack:{expected['team']}:{CHANNEL}",
            [Text(t) for t in texts], reply_to=THREAD))
    except DeliveryError as exc:
        require(exc.receipt.status == 'partial', 'Unexpected first delivery outcome; do not rerun blindly')
    else:
        raise ProbeFailure('Controlled rejection did not fire')
    with pool.connection() as conn:
        rows = conn.execute('SELECT * FROM outbox').fetchall()
    require(len(rows) == 1, 'Expected one connection-private ledger row')
    row = rows[0]
    require(row['status'] == 'failed' and row['attempts'] == 1
            and [p.md for p in parts_from_ledger(row['parts_json'])] == [texts[1]],
            'Ledger did not retain exactly the unsent semantic part')
    worker = asyncio.create_task(root._outbox_worker())
    try:
        deadline = time.monotonic() + 85
        while time.monotonic() < deadline:
            await asyncio.sleep(1)
            with pool.connection() as conn:
                row = conn.execute('SELECT * FROM outbox').fetchone()
            if row['status'] == 'sent' or row['attempts'] > 1:
                break
        require(row['status'] == 'sent' and row['attempts'] == 2,
                'Worker did not settle the one replay; inspect messages before retrying')
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
    require([p['text'] for p in sdk.sent] == texts and sdk.calls == 3,
            'Observed send sequence was not A, rejected B, B')
    require(len({p['ts'] for p in sdk.sent}) == 2, 'Missing two distinct Slack message receipts')
    return {'test': 'isolated-outbox', 'status': 'pass', 'marker': marker,
            'messages': sdk.sent, 'attempts': row['attempts'],
            'fault': 'injected pre-send429; not a real Slack outage',
            'ledger': 'connection-private temporary table; not a crash recovery test'}


async def outbox_probe(settings, expected):
    import aiohttp
    from hidden_layer.db import pg_conninfo
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
    from slack_sdk.web.async_client import AsyncWebClient

    with ConnectionPool(pg_conninfo(settings, application_name='ola42-isolated-outbox'),
            min_size=1, max_size=1, timeout=5, configure=configure_temp_outbox,
            kwargs={'row_factory': dict_row, 'autocommit': True,
                    'options': '-c statement_timeout=5000 -c lock_timeout=3000'}) as pool:
        pool.wait(timeout=10)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            client = AsyncWebClient(token=settings.slack_bot_token, session=session,
                                    timeout=10, retry_handlers=[])
            return await exercise_outbox(pool, client, expected)


def main():
    from hidden_layer.config import Settings

    mode, expected = sys.argv[1], json.loads(sys.argv[2])
    require(mode in {'dedupe-replay', 'approval-prepare', 'approval-audit', 'outbox-probe'}, 'Unknown probe mode')
    settings = Settings()
    guard(settings, expected, os.environ.get('HL_BUILD_SHA'))
    with read_only_connection(settings) as conn:
        actual = conn.execute('SELECT current_database() AS db, current_user AS role').fetchone()
        require(actual == {'db': 'hl_ola42test', 'role': 'ola42test'}, 'Live database identity changed')
        if mode == 'dedupe-replay':
            result = duplicate_replay(settings, expected, conn)
        elif mode == 'approval-prepare':
            marker, since = approval_checkpoint(expected)
            result = approval_audit(expected, conn)
            require(result['status'] == 'not_run', 'Fresh approval marker already has activity')
            result = {'test': 'foreground-cancel', 'status': 'ready', 'marker': marker, 'since': since,
                      'channel': CHANNEL, 'thread': THREAD,
                      'tool': APPROVAL_TOOL, 'automation_rows': 0,
                      'request': f'Call cancel_automation exactly once with automation_id="{marker}". '
                      'Use only this exact ID; do not select any other automation or create tasks, '
                      'automations or code. Report the tool outcome.'}
        elif mode == 'approval-audit':
            result = approval_audit(expected, conn)
        else:
            result = asyncio.run(asyncio.wait_for(outbox_probe(settings, expected), timeout=115))
    print(json.dumps(result))
    return 0 if result['status'] in {'pass', 'ready'} else 2


if __name__ == '__main__':
    try:
        # Separate Linux probe process only. A lost SSH caller cannot leave a
        # long-running sender behind, even during pool/session cleanup.
        signal.alarm(140)
        raise SystemExit(main())
    except Exception as error:  # noqa: BLE001 - CLI errors must not expose credentials or payloads
        detail = str(error) if isinstance(error, ProbeFailure) else type(error).__name__
        print(json.dumps({'status': 'error', 'error': detail}))
        raise SystemExit(1)
