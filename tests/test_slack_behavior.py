"""Probe guards grounded in the candidate ingress, approval and outbox contracts."""
import asyncio
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('slack_behavior', ROOT / 'services/slack-acceptance/behavior.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

EXPECTED = {'org': 'ola42test', 'build': 'reviewed-build', 'team': 'T1', 'app': 'A1', 'bot': 'U1'}
MARKER = probe.APPROVAL_MARKER + '-' + 'c' * 24


def settings():
    return SimpleNamespace(org='ola42test', pg_dbname='hl_ola42test', pg_user='ola42test',
        slack_team_id='T1', slack_api_app_id='A1', slack_bot_user_id='U1', slack_edge_key='test-key')


@pytest.mark.parametrize('field', ['org', 'pg_dbname', 'pg_user', 'slack_team_id', 'slack_api_app_id', 'slack_bot_user_id'])
def test_wrong_org_database_or_slack_identity_fails_before_io(field):
    cfg = settings()
    setattr(cfg, field, 'other')
    with pytest.raises(probe.ProbeFailure):
        probe.guard(cfg, EXPECTED, EXPECTED['build'])


def test_candidate_build_is_required():
    probe.guard(settings(), EXPECTED, EXPECTED['build'])
    with pytest.raises(probe.ProbeFailure, match='build'):
        probe.guard(settings(), EXPECTED, 'old-build')


def test_no_approval_is_not_a_passing_cancel_and_executed_task_is_failure():
    assert probe.approval_summary([], 0, MARKER, 0)['status'] == 'not_run'
    assert probe.approval_summary([], 1, MARKER, 0)['status'] == 'fail'
    assert probe.approval_summary([], 0, MARKER, 1)['status'] == 'fail'


@pytest.mark.parametrize('change', [None, 'missing', 'expired', 'future', 'naive'])
def test_approval_checkpoint_is_fresh_and_bounded(change):
    context = {**EXPECTED, 'approval_marker': probe.APPROVAL_MARKER + '-' + 'a' * 24,
               'approval_since': datetime.now(timezone.utc).isoformat()}
    if change == 'missing': context.pop('approval_marker')
    if change == 'expired': context['approval_since'] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    if change == 'future': context['approval_since'] = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    if change == 'naive': context['approval_since'] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    if change is None:
        assert probe.approval_checkpoint(context)[0] == context['approval_marker']
    else:
        with pytest.raises(probe.ProbeFailure): probe.approval_checkpoint(context)


@pytest.mark.parametrize('change', [None, 'pending', 'actor', 'task_id', 'tool', 'task_count', 'multiple',
                                    'wrong_target', 'invalid_args', 'existing_automation'])
def test_cancel_requires_the_saved_terminal_verdict_and_no_dispatch(change):
    row = {'status': 'dismissed', 'decided_by': 'system:slack-degrade', 'task_id': '',
           'calls_json': json.dumps([{'tool': 'cancel_automation',
                                     'arguments': json.dumps({'automation_id': MARKER})}])}
    if change == 'pending': row['status'] = 'pending'
    if change == 'actor': row['decided_by'] = 'another-actor'
    if change == 'task_id': row['task_id'] = 'started-task'
    if change == 'tool': row['calls_json'] = json.dumps([{'tool': 'another-tool'}])
    if change == 'wrong_target': row['calls_json'] = json.dumps([{'tool': 'cancel_automation', 'arguments': '{"automation_id":"other"}'}])
    if change == 'invalid_args': row['calls_json'] = json.dumps([{'tool': 'cancel_automation', 'arguments': 'invalid'}])
    result = probe.approval_summary([row, row] if change == 'multiple' else [row], int(change == 'task_count'),
                                    MARKER, int(change == 'existing_automation'))
    assert result['status'] == ('pass' if change is None else 'fail')
    assert 'calls_json' not in result and 'state_json' not in result


def test_actual_sdk_interrupts_absent_id_cancellation_before_any_lookup():
    """Candidate tool plus real SDK; only the model response is deterministic."""
    pytest.importorskip('hidden_layer')
    from agents import Agent, RunConfig, Runner
    from agents.items import ModelResponse
    from agents.models.interface import Model
    from agents.usage import Usage
    from hidden_layer.runtime.task_tools import make_dispatch_tools
    from openai.types.responses import ResponseFunctionToolCall

    def no_lookup(): pytest.fail('Cancellation body ran before approval')
    dispatcher = SimpleNamespace(_pool=None, _settings=SimpleNamespace(vendor_keys=dict),
                                 list_automations=no_lookup)
    tools = make_dispatch_tools(dispatcher, chat_id=f'slack:T1:{probe.CHANNEL}',
        session_id='test-session', sender_id='T1:U2', speaker='Test owner')
    tool = next(t for t in tools if t.name == 'cancel_automation')

    class CallModel(Model):
        async def get_response(self, *args, **kwargs):
            return ModelResponse(output=[ResponseFunctionToolCall(type='function_call', id='fc-test',
                call_id='call-test', name='cancel_automation',
                arguments=json.dumps({'automation_id': MARKER}))], usage=Usage(), response_id='r-test')
        def stream_response(self, *args, **kwargs): raise NotImplementedError

    result = asyncio.run(Runner.run(Agent(name='Approval contract', model=CallModel(), tools=[tool]),
        input='Cancel the exact absent test ID.', run_config=RunConfig(tracing_disabled=True)))
    assert len(result.interruptions) == 1
    assert result.interruptions[0].raw_item.name == 'cancel_automation'
    assert json.loads(result.interruptions[0].raw_item.arguments) == {'automation_id': MARKER}


class Query:
    def __init__(self, one=None, rows=None): self.one, self.rows = one, rows
    def fetchone(self): return self.one
    def fetchall(self): return self.rows


class ReceiptStore:
    def __init__(self, seen=True, users=('T1:U2',)):
        self.seen, self.users = seen, users
        self.queries = []

    def execute(self, sql, params):
        self.queries.append((sql, params))
        assert sql.startswith('SELECT')
        if 'webhook_seen' in sql:
            return Query(one={'exists': 1} if self.seen else None)
        return Query(rows=[{'external_id': x} for x in self.users])


@pytest.mark.parametrize('store', [ReceiptStore(seen=False), ReceiptStore(users=()),
                                  ReceiptStore(users=('T1:U2', 'T1:U3'))])
def test_replay_cannot_manufacture_a_new_event_or_guess_an_owner(monkeypatch, store):
    def no_network(*args, **kwargs): pytest.fail('Guard allowed a network request')
    monkeypatch.setattr(probe.urllib.request, 'urlopen', no_network)
    with pytest.raises(probe.ProbeFailure):
        probe.duplicate_replay(settings(), EXPECTED, store)


def test_known_event_replays_both_semantic_shapes_and_requires_duplicate_acks(monkeypatch):
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{"ok":true,"duplicate":true}'
    requests = []
    def post(request, timeout):
        requests.append(request)
        assert request.full_url == 'https://ola42test.stevin.app/webhook/slack'
        return Response()
    monkeypatch.setattr(probe.urllib.request, 'urlopen', post)
    assert probe.duplicate_replay(settings(), EXPECTED, ReceiptStore())['duplicate_acks'] == 2
    payloads = [json.loads(r.data) for r in requests]
    assert [p['payload']['event']['type'] for p in payloads] == ['app_mention', 'message']
    assert {p['payload']['event']['ts'] for p in payloads} == {probe.THREAD}
    assert all(r.get_header('X-hl-edge-signature').startswith('v1=') for r in requests)


def test_plain_ok_cannot_count_as_a_duplicate_ack(monkeypatch):
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{"ok":true}'
    monkeypatch.setattr(probe.urllib.request, 'urlopen', lambda *a, **kw: Response())
    with pytest.raises(probe.ProbeFailure, match='explicitly'):
        probe.duplicate_replay(settings(), EXPECTED, ReceiptStore())


@pytest.fixture(scope='module')
def production_schema(tmp_path_factory):
    """Optional integration: the exact HIDE checkout and real migrated Postgres."""
    hl = pytest.importorskip('hidden_layer', reason='Run with the reviewed HIDE dev environment')
    pgserver = pytest.importorskip('pgserver')
    import argparse

    from alembic import command
    from alembic.config import Config

    server = pgserver.get_server(tmp_path_factory.mktemp('behavior-pg'))
    try:
        uri = server.get_uri()
        cfg = Config(str(Path(hl.__file__).resolve().parents[2] / 'alembic.ini'))
        cfg.cmd_opts = argparse.Namespace(x=[f'url={uri}'])
        command.upgrade(cfg, 'head')
        yield uri
    finally:
        server.cleanup()


@pytest.fixture
def private_outbox(production_schema):
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    with ConnectionPool(production_schema, min_size=1, max_size=1, configure=probe.configure_temp_outbox,
                        kwargs={'row_factory': dict_row, 'autocommit': True}) as pool:
        pool.wait(timeout=10)
        yield pool


def test_private_ledger_does_not_touch_public_rows_or_serial_sequence(private_outbox):
    from hidden_layer.outbox import store

    with private_outbox.connection() as conn:
        before = conn.execute('SELECT last_value, is_called FROM public.outbox_id_seq').fetchone()
        count = conn.execute('SELECT count(*) AS n FROM public.outbox').fetchone()
    oid = store.record(private_outbox, 'slack:T1:C1', 'temporary test record')
    store.mark_failed(private_outbox, oid, 'controlled failure')
    with private_outbox.connection() as conn:
        assert conn.execute('SELECT last_value, is_called FROM public.outbox_id_seq').fetchone() == before
        assert conn.execute('SELECT count(*) AS n FROM public.outbox').fetchone() == count
        assert conn.execute('SELECT status FROM pg_temp.outbox').fetchone()['status'] == 'failed'


def test_real_worker_replays_only_unsent_part_with_network_free_sdk(private_outbox):
    class SDK:
        def __init__(self): self.sent = 0
        async def auth_test(self): return {'team_id': 'T1', 'user_id': 'U1'}
        async def chat_postMessage(self, **kwargs):
            self.sent += 1
            return {'ts': f'1700000000.{self.sent:06}', 'channel': kwargs['channel']}
        async def chat_getPermalink(self, **kwargs): raise AssertionError('No permalink requested')

    receipt = asyncio.run(probe.exercise_outbox(private_outbox, SDK(), EXPECTED))
    assert receipt['status'] == 'pass' and len(receipt['messages']) == 2
    assert receipt['messages'][0]['text'].endswith('part A')
    assert receipt['messages'][1]['text'].endswith('part B')


def test_unknown_first_send_never_starts_a_replay_worker(private_outbox, monkeypatch):
    from hidden_layer.app import App

    async def forbidden_worker(self): pytest.fail('Unknown send started an automatic replay')
    class SDK:
        async def auth_test(self): return {'team_id': 'T1', 'user_id': 'U1'}
        async def chat_postMessage(self, **kwargs): raise TimeoutError('response lost')
    monkeypatch.setattr(App, '_outbox_worker', forbidden_worker)
    with pytest.raises(probe.ProbeFailure, match='Unexpected first delivery outcome'):
        asyncio.run(probe.exercise_outbox(private_outbox, SDK(), EXPECTED))


def test_supplied_sdk_session_has_a_real_ten_second_deadline(monkeypatch):
    pytest.importorskip('hidden_layer')
    import psycopg_pool

    class Pool:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def wait(self, **kwargs): pass
    async def inspect(pool, client, expected):
        assert client.session.timeout.total == 10
        assert client.retry_handlers == []
        return {'status': 'pass'}
    monkeypatch.setattr(psycopg_pool, 'ConnectionPool', Pool)
    monkeypatch.setattr(probe, 'exercise_outbox', inspect)
    cfg = settings()
    cfg.pg_host, cfg.pg_port, cfg.pg_password, cfg.slack_bot_token = 'localhost', 5432, 'fake', 'fake'
    assert asyncio.run(probe.outbox_probe(cfg, EXPECTED))['status'] == 'pass'


def test_historical_or_other_thread_approval_cannot_pass_fresh_audit(production_schema):
    from hidden_layer import approvals
    from hidden_layer.console import auth
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    context = {**EXPECTED, 'approval_marker': probe.APPROVAL_MARKER + '-' + 'b' * 24,
               'approval_since': datetime.now(timezone.utc).isoformat()}
    with ConnectionPool(production_schema, kwargs={'row_factory': dict_row}) as pool:
        user = auth.create_user(pool, 'probe-owner@example.test', 'test-password', role='owner')
        with pool.connection() as conn:
            conn.execute("INSERT INTO user_identities (person_id, provider, kind, external_id, created, updated) "
                         "VALUES (%s, 'slack', 'user_id', 'T1:U2', now(), now())", (user['id'],))
        def save(thread):
            return approvals.save(pool, chat_id=f'slack:T1:{probe.CHANNEL}',
                session_id=f'grp:ola42test:slack:T1:{probe.CHANNEL}:{thread}',
                workflow='general', query=context['approval_marker'], person_id=user['id'],
                sender_id='T1:U2', speaker='Test owner', author_login='', state_json='{}',
                calls=[{'tool': 'cancel_automation',
                        'arguments': json.dumps({'automation_id': context['approval_marker']})}])
        old = save(probe.THREAD)
        approvals.take(pool, old, status='dismissed', decided_by='system:slack-degrade')
        with pool.connection() as conn:
            conn.execute('UPDATE pending_approvals SET created=%s WHERE id=%s',
                ((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), old))
            assert probe.approval_audit(context, conn)['status'] == 'not_run'
        other = save('another-thread')
        approvals.take(pool, other, status='dismissed', decided_by='system:slack-degrade')
        with pool.connection() as conn:
            assert probe.approval_audit(context, conn)['status'] == 'not_run'
        current = save(probe.THREAD)
        approvals.take(pool, current, status='dismissed', decided_by='system:slack-degrade')
        with pool.connection() as conn:
            assert probe.approval_audit(context, conn)['status'] == 'pass'


def test_manager_executes_only_candidate_core_with_source_on_stdin(monkeypatch):
    spec = importlib.util.spec_from_file_location('slack_behavior_operator', ROOT / '.github/scripts/slack-acceptance.py')
    op = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(op)
    calls = []
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stdout='{"status":"pass"}\n', stderr='', returncode=0)
    monkeypatch.setattr(op.subprocess, 'run', run)
    cfg = SimpleNamespace(node_ssh_key_path='/unused', node_known_hosts_path='/unused', node_ssh_user='operator')
    op.behavior_probe(cfg, {'address': '127.0.0.1', 'bot_user_id': 'U1'}, 'dedupe-replay')
    args, kw = calls[0]
    assert args[0] == 'ssh' and 'ola42test_core' in args[-1]
    assert op.CORE_IMAGE in args[-1] and '/usr/local/bin/hl-entry.sh python -' in args[-1]
    assert 'slack_bot_token' not in args[-1] and kw['timeout'] == 180
    assert kw['input'] == (ROOT / 'services/slack-acceptance/behavior.py').read_text()


def test_manager_preserves_nonpassing_receipt_without_exposing_stderr(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location('slack_behavior_operator_receipt', ROOT / '.github/scripts/slack-acceptance.py')
    op = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(op)
    monkeypatch.setattr(op.subprocess, 'run', lambda *a, **kw: SimpleNamespace(
        stdout='{"status":"not_run"}', stderr='NEVER-PRINT-THIS', returncode=2))
    cfg = SimpleNamespace(node_ssh_key_path='/unused', node_known_hosts_path='/unused', node_ssh_user='operator')
    with pytest.raises(RuntimeError, match='not passed'):
        op.behavior_probe(cfg, {'address': '127.0.0.1', 'bot_user_id': 'U1'}, 'dedupe-replay')
    captured = capsys.readouterr()
    assert 'not_run' in captured.out and 'NEVER-PRINT-THIS' not in captured.out + captured.err
