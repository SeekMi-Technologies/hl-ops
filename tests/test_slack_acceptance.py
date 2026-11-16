"""Deployment boundaries: identities, resource ownership, secrets and negative probes."""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


op = load('slack_operator', ROOT / '.github/scripts/slack-acceptance.py')
entry = load('slack_entry', ROOT / 'services/slack-acceptance/entry.py')


@pytest.mark.parametrize('scopes, permitted', [
    ('chat:write, channels:history', True),
    ('chat:write', False),
    ('channels:history, groups:history', False),
])
def test_recap_preflight_requires_public_history_only(monkeypatch, scopes, permitted):
    class Response:
        headers = {'x-oauth-scopes': scopes}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(op, 'slack_identity', lambda token: 'UTEST')
    monkeypatch.setattr(op.urllib.request, 'urlopen', lambda request, timeout: Response())
    if permitted:
        op.verify_recap_grant('fake-test-token', {'bot_user_id': 'UTEST'})
    else:
        with pytest.raises(RuntimeError, match='public-only history grant'):
            op.verify_recap_grant('fake-test-token', {'bot_user_id': 'UTEST'})


@pytest.mark.parametrize('starting_image', ['cards', 'previous_recap', 'current_recap'])
@pytest.mark.parametrize('failed_probe', [False, True])
def test_recap_rollout_changes_only_test_core(monkeypatch, starting_image, failed_probe):
    candidate = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:' + '1' * 64
    image, variables, build = {
        'cards': (op.SLACK_CARDS_IMAGE, [], op.SLACK_CARDS_BUILD),
        'previous_recap': (op.SLACK_PREVIOUS_RECAP_IMAGE, [op.SLACK_RECAP_CHANNELS],
                           op.SLACK_PREVIOUS_RECAP_BUILD),
        'current_recap': (candidate, [op.SLACK_RECAP_CANARY], op.SLACK_RECAP_BUILD),
    }[starting_image]
    previous = {'Image': image, 'Env': variables}
    current = {'Image': candidate, 'Env': [op.SLACK_RECAP_CHANNELS]}
    states = iter([previous, current, current, previous])
    ran = []
    verified = []
    probes = iter([None, RuntimeError('failed signed probe after release') if failed_probe else None])

    def probe(_, *, read_logs):
        assert callable(read_logs)
        result = next(probes)
        if result:
            raise result

    def command(args):
        ran.append(args)
        return op.SLACK_RECAP_BUILD if args[:2] == ['docker', 'run'] else ''

    def verify(*args, image, build, edge_image):
        verified.append((image, build))

    monkeypatch.setattr(op, 'SLACK_RECAP_IMAGE', candidate)
    monkeypatch.setattr(op, 'core_container', lambda: next(states))
    monkeypatch.setattr(op, 'verify_slack_core_config', lambda *args, **kwargs: None)
    monkeypatch.setattr(op, 'core_query', lambda *args: op.SLACK_ADMIN_REVISION)
    monkeypatch.setattr(op, 'owner_binding', lambda *args: 'fixture-owner')
    monkeypatch.setattr(op, 'verify_recap_grant', lambda *args: None)
    monkeypatch.setattr(op, 'verify', verify)
    monkeypatch.setattr(op, 'guard_edge', lambda *args, **kwargs: None)
    monkeypatch.setattr(op, 'test_route_status', lambda *args: 'active')
    monkeypatch.setattr(op, 'signed_probe', probe)
    monkeypatch.setattr(op, 'preflight', lambda *args: None)
    monkeypatch.setattr(op, 'command', command)
    args = (None, {}, {'node': 'fixture-node'}, {'slack_bot_token': 'fixture'}, {'signing_secret': 'fixture'})
    if failed_probe:
        with pytest.raises(RuntimeError, match='failed signed probe'):
            op.upgrade_recap(*args)
    else:
        op.upgrade_recap(*args)
    updates = [args for args in ran if args[:2] == ['docker', 'service']]
    image_args = [] if image == candidate else ['--with-registry-auth', '--image', candidate]
    expected = [
        ['docker', 'service', 'update', '--detach=false', *image_args,
         '--env-add', op.SLACK_RECAP_CHANNELS, 'ola42test_core'],
    ]
    if failed_probe:
        expected.append(['docker', 'service', 'rollback', '--detach=false', 'ola42test_core'])
    assert updates == expected
    assert verified == [(image, build), (candidate, op.SLACK_RECAP_BUILD)] + (
        [(image, build)] if failed_probe else []
    )


def test_card_diagnostic_emits_only_requested_status_and_failure_codes():
    logs = '\n'.join([
        '2026-11-14T15:49:01.000Z INFO "POST /slack/interactions HTTP/1.1" 503 Service Unavailable',
        '2026-11-14T15:49:01.101Z psycopg.OperationalError: password=secret',
        '2026-11-14T15:49:01.102Z forwarded private text',
        '2026-11-14T15:49:02.000Z inbound slack: duplicate event question:slack:TEAM:CHANNEL:1.2 dropped',
        '2026-11-14T15:51:01.000Z INFO "POST /slack/interactions HTTP/1.1" 200 OK',
    ])
    assert list(op.card_log_receipts(logs)) == [
        ['2026-11-14T15:49:01Z', 'http', '503'],
        ['2026-11-14T15:49:01Z', 'edge_database_error', 'OperationalError'],
        ['2026-11-14T15:49:02Z', 'core_duplicate_selection'],
    ]


def test_public_route_waits_for_replacement_edge(monkeypatch):
    replies = iter([RuntimeError('HTTP 404'), {'status': 'ok'}])
    def probe(host, path):
        assert (host, path) == ('ola42edge', 'healthz')
        result = next(replies)
        if isinstance(result, RuntimeError):
            raise result
        return result
    monkeypatch.setattr(op, 'public_json', probe)
    monkeypatch.setattr(op.time, 'sleep', lambda _: None)
    op.verify_public_route('ola42edge', 'healthz', 'status', 'ok')


def test_stack_has_private_persistent_route_store_and_exact_images():
    spec = op.stack(ROOT, 'dedicated-worker', 'operation-1')
    edge, db = spec['services']['edge'], spec['services']['route-db']
    assert set(spec['services']) == {'edge', 'route-db'}
    assert db['networks'] == ['routes'] and 'ports' not in db
    assert spec['networks']['routes']['internal'] is True
    assert db['volumes'] == ['routes:/var/lib/postgresql/data']
    assert spec['volumes']['routes']['labels'] == {'ola42.owner': 'operation-1'}
    for service in (edge, db):
        assert '@sha256:' in service['image']
        assert service['deploy']['placement']['constraints'] == ['node.hostname==dedicated-worker']
        assert service['deploy']['labels']['ola42.owner'] == 'operation-1'
    assert edge['command'] == ['serve']  # startup can never activate/re-activate a route
    assert edge['read_only']
    assert edge['deploy']['labels']['traefik.swarm.network'] == 'traefik-public'
    assert 'connect.stevin.app' not in json.dumps(spec)
    assert 'slack_bot_token' not in json.dumps(spec)
    assert edge['deploy']['labels']['traefik.http.routers.ola42edge.rule'] == (
        'Host(`ola42edge.stevin.app`) && '
        '(Path(`/slack/events`) || Path(`/slack/interactions`) || Path(`/healthz`))'
    )


def test_secret_entry_exports_only_edge_credentials_and_escapes_password(tmp_path):
    for key, value in {'signing_secret': 'test-signing', 'envelope_key': 'test-envelope',
                       'route_db_password': 'not/a:real@password'}.items():
        (tmp_path / key).write_text(value)
    env = entry.environment(tmp_path)
    assert env['HLEDGE_DATABASE_URL'] == 'postgresql://slackroute:not%2Fa%3Areal%40password@route-db:5432/slackroute'
    assert env['HLEDGE_KEY_OLA42TEST'] == 'test-envelope'
    assert len(env) == 4
    (tmp_path / 'signing_secret').write_text('')
    with pytest.raises(ValueError, match='signing_secret'):
        entry.environment(tmp_path)


@pytest.mark.parametrize('failure', [None, 'team', 'not_bot', 'app', 'deleted', 'api_error'])
def test_token_is_bound_to_approved_team_and_app(monkeypatch, failure):
    auth = {'ok': True, 'team_id': op.TEAM, 'user_id': 'U1234', 'bot_id': 'B1234'}
    user = {'ok': True, 'user': {'is_bot': True, 'deleted': False, 'profile': {'api_app_id': op.APP}}}
    if failure == 'team': auth['team_id'] = 'OTHER'
    if failure == 'not_bot': user['user']['is_bot'] = False
    if failure == 'app': user['user']['profile']['api_app_id'] = 'OTHER'
    if failure == 'deleted': user['user']['deleted'] = True
    if failure == 'api_error': auth['ok'] = False
    class Response:
        def __init__(self, value): self.value = value
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps(self.value).encode()
    seen = []
    def urlopen(req, timeout):
        seen.append(req)
        return Response(auth if req.full_url.endswith('auth.test') else user)
    monkeypatch.setattr(op.urllib.request, 'urlopen', urlopen)
    if failure:
        with pytest.raises(RuntimeError): op.slack_identity('fake-token')
    else:
        assert op.slack_identity('fake-token') == 'U1234'
    assert all('fake-token' not in r.full_url and r.get_header('Authorization') == 'Bearer fake-token' for r in seen)


@pytest.mark.parametrize('exists,owned', [(False, False), (True, False), (True, True)])
def test_edge_retry_never_adopts_unowned_service(monkeypatch, tmp_path, exists, owned):
    monkeypatch.setattr(op, 'STATE', tmp_path)
    (tmp_path / 'edge-started').touch()
    def command(args, **kwargs):
        if args[:3] == ['docker', 'service', 'ls']:
            return 'ola42edge_edge' if exists else ''
        if args[:3] == ['docker', 'service', 'inspect']:
            return json.dumps([{'Spec': {'Name': 'ola42edge_edge',
                'Labels': {'ola42.owner': 'ours' if owned else 'theirs'},
                'TaskTemplate': {'ContainerSpec': {'Image': op.EDGE_IMAGE}}}}])
        return ''
    monkeypatch.setattr(op, 'command', command)
    cfg = SimpleNamespace(node_ssh_key_path=Path('/unused'), node_known_hosts_path=Path('/unused'), node_ssh_user='operator')
    owner = {'operation_id': 'ours', 'address': '127.0.0.1'}
    if exists and not owned:
        with pytest.raises(RuntimeError, match='another edge service'): op.guard_edge(cfg, owner)
    else:
        op.guard_edge(cfg, owner)


def test_edge_secret_cannot_be_replaced_or_printed(monkeypatch, capsys):
    calls = []
    def command(args, **kwargs):
        calls.append((args, kwargs))
        if args[1:3] == ['secret', 'ls']: return 'ola42edge_envelope_key'
        return json.dumps([{'Spec': {'Labels': {'ola42.fingerprint': 'wrong'}}}])
    monkeypatch.setattr(op, 'command', command)
    with pytest.raises(RuntimeError, match='unowned edge secret'):
        op.secret_create('ola42edge_envelope_key', 'not-a-real-secret')
    assert all('not-a-real-secret' not in str(args) for args, _ in calls)
    assert not capsys.readouterr().out


def test_real_core_renderer_keeps_canonical_identity_and_optional_secret_isolation(tmp_path):
    shutil.copytree(ROOT / 'bin', tmp_path / 'bin')
    shutil.copyfile(ROOT / 'base.toml', tmp_path / 'base.toml')
    orgdir = tmp_path / 'orgs/ola42test'
    orgdir.mkdir(parents=True)
    config = (ROOT / 'services/slack-acceptance/org.toml').read_text().replace('__BOT_USER_ID__', 'U123').replace('__NODE__', 'worker')
    (orgdir / 'config.toml').write_text(config)
    spec = json.loads(subprocess.check_output([sys.executable, str(tmp_path / 'bin/render.py'), op.ORG, op.CORE_IMAGE]))
    service = spec['services']['core']
    env = service['environment']
    assert env['HL_AUTH_ENABLED'] == env['HL_SLACK_BOT_ENABLED'] == 'true'
    assert env['HL_ORG'] == env['HL_TENANT_ID'] == env['HL_PG_USER'] == op.ORG
    assert env['HL_PG_DBNAME'] == 'hl_ola42test'
    for flag in ('WA', 'WEB_LIVE', 'PHONE_LIVE', 'PHONE_SIP', 'PHONE_VERIFICATION', 'REALTIME_AUDIO_RECORDING'):
        assert env['HL_' + flag + '_ENABLED'] == 'false'
    assert env['HL_CODE_EXEC_ENABLED'] == env['HL_CLI_SANDBOX_ENABLED'] == 'true'
    assert {'source': 'ola42test_slack_bot_token', 'target': 'slack_bot_token'} in service['secrets']
    assert all(s['source'] != 'ola42edge_signing_secret' for s in service['secrets'])
    assert service['image'] == op.CORE_IMAGE


@pytest.mark.parametrize('missing', ['unsigned', 'challenge', 'forward'])
def test_transport_probe_cannot_pass_without_both_signatures_and_forward_receipt(monkeypatch, missing):
    class Response:
        status = 200
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps(self.body).encode()
    def urlopen(req, timeout):
        body = json.loads(req.data)
        assert 'text' not in body and 'user' not in body.get('event', {})
        if not req.get_header('X-slack-signature'):
            if missing == 'unsigned': return Response({})
            raise op.urllib.error.HTTPError(req.full_url, 401, '', {}, None)
        return Response({'challenge': 'wrong' if missing == 'challenge' else body.get('challenge')})
    monkeypatch.setattr(op.urllib.request, 'urlopen', urlopen)
    monkeypatch.setattr(op, 'command', lambda *args, **kwargs: '')
    with pytest.raises(RuntimeError): op.signed_probe('test-signing')


def test_card_upgrade_restores_previous_image_after_route_check_fails(monkeypatch):
    live = {'Image': op.SLACK_PREVIOUS_CARDS_IMAGE}
    live_edge = {'Image': op.EDGE_IMAGE}
    candidate_edge = 'ghcr.io/seekmi-technologies/hl-edge@sha256:' + '1' * 64
    changed = []
    monkeypatch.setattr(op, 'SLACK_CARDS_EDGE_IMAGE', candidate_edge)
    monkeypatch.setattr(op, 'core_container', lambda: live)
    monkeypatch.setattr(op, 'inspect', lambda kind, names: [{
        'Spec': {'TaskTemplate': {'ContainerSpec': live_edge}},
    }] if kind == 'service' and names == ['ola42edge_edge'] else pytest.fail('Unexpected service'))
    monkeypatch.setattr(op, 'verify_slack_core_config', lambda *args, **kwargs: None)
    monkeypatch.setattr(op, 'core_query', lambda *args:
                        op.SLACK_ADMIN_REVISION if 'alembic_version' in args[-1] else '0')
    monkeypatch.setattr(op, 'owner_binding', lambda *args: 'binding')
    monkeypatch.setattr(op, 'slack_identity', lambda *_: 'test-bot')
    monkeypatch.setattr(op, 'verify', lambda cfg, owner, *, image, build, edge_image:
                        (image, edge_image) == (live['Image'], live_edge['Image'])
                        or pytest.fail('Unexpected live image pair'))
    monkeypatch.setattr(op, 'guard_edge', lambda *args, **kwargs: None)
    monkeypatch.setattr(op, 'test_route_status', lambda *_: 'active')
    monkeypatch.setattr(op, 'preflight', lambda *_: None)
    monkeypatch.setattr(op, 'enable_card_route', lambda *args, **kwargs: False)

    def command(args):
        if args[:2] == ['docker', 'run']:
            return op.SLACK_CARDS_BUILD
        if args[:3] == ['docker', 'service', 'update']:
            target = {'ola42test_core': live, 'ola42edge_edge': live_edge}[args[-1]]
            target['Image'] = args[args.index('--image') + 1]
            changed.append((args[-1], target['Image']))
        return ''

    def verify_interaction_route(_cfg, _owner, _secret):
        raise RuntimeError('test route verification failed')

    monkeypatch.setattr(op, 'command', command)
    monkeypatch.setattr(op, 'verify_interaction_route', verify_interaction_route)
    with pytest.raises(RuntimeError, match='test route verification failed'):
        op.upgrade_cards(None, {}, {'bot_user_id': 'test-bot', 'node': 'test-node'},
                         {'slack_bot_token': 'test-token'}, {'signing_secret': 'test-key'})

    assert changed == [
        ('ola42edge_edge', candidate_edge), ('ola42test_core', op.SLACK_CARDS_IMAGE),
        ('ola42test_core', op.SLACK_PREVIOUS_CARDS_IMAGE), ('ola42edge_edge', op.EDGE_IMAGE),
    ]


def test_workflow_scopes_feature_ref_and_cannot_run_shared_mutation_in_parallel():
    workflow = yaml.safe_load((ROOT / '.github/workflows/manager-diagnostics.yml').read_text())
    job = workflow['jobs']['slack-acceptance']
    assert job['permissions'] == {'contents': 'read'}
    assert job['steps'][0]['with']['ref'] == '${{ github.sha }}'
    guard = next(s['run'] for s in job['steps'] if s.get('name') == 'Guard scope')
    assert 'test/ola42-slack-acceptance' in guard
    assert 'core-upgrade) [[ "$GITHUB_REF_NAME" == test/ola42-slack-email-rollout ||' in guard
    assert '"$GITHUB_REF_NAME" == test/ola42-slack-s3-cards ]]' in guard
    assert 'admin-sign-in-check) [[ "$GITHUB_REF_NAME" == test/ola42-slack-email-rollout ]]' in guard
    assert 'bot-token-revoke) [[ "$GITHUB_REF_NAME" == test/ola42-slack-email-rollout ]]' in guard
    assert 'bot-token-replace) [[ "$GITHUB_REF_NAME" == test/ola42-slack-email-rollout ]]' in guard
    assert '"$RECORDING" == none && "$PRUNE" == false' in guard
    assert 'slack_operation' in workflow['jobs']['inspect']['if']
    runner = (ROOT / '.github/scripts/run-slack-acceptance.sh').read_text()
    assert 'git push' not in runner and '~/hl-ops' not in runner


@pytest.mark.parametrize('verification_fails', [False, True])
def test_interaction_route_changes_only_the_test_edge_and_restores_on_failure(
    monkeypatch, verification_fails,
):
    calls = []
    monkeypatch.setattr(op, 'guard_edge', lambda *args, **kwargs: None)
    monkeypatch.setattr(op, 'inspect', lambda *_: [
        {'Spec': {'Labels': {op.ROUTER_LABEL: op.PREVIOUS_RULE}}},
    ])
    monkeypatch.setattr(op, 'command', lambda args: calls.append(args))

    def verify(*_):
        if verification_fails:
            raise RuntimeError('Signed callback failed')

    monkeypatch.setattr(op, 'verify_interaction_route', verify)
    if verification_fails:
        with pytest.raises(RuntimeError, match='Signed callback failed'):
            op.enable_card_route(None, {}, 'fixture')
    else:
        op.enable_card_route(None, {}, 'fixture')
    rules = [op.INTERACTION_RULE, op.PREVIOUS_RULE] if verification_fails else [op.INTERACTION_RULE]
    assert calls == [
        ['docker', 'service', 'update', '--detach=false', '--label-add',
         f'{op.ROUTER_LABEL}={rule}', 'ola42edge_edge'] for rule in rules
    ]


@pytest.mark.parametrize('override', ['HL_SLACK_TEAM_ID', 'HL_SLACK_EMAIL_LINK_ENABLED', 'smtp_password'])
def test_core_rollout_requires_the_existing_slack_and_smtp_wiring(override):
    env = {'HL_TENANT_ID': op.ORG, 'HL_PG_DBNAME': 'hl_ola42test', 'HL_SLACK_BOT_ENABLED': 'true',
           'HL_SLACK_TEAM_ID': op.TEAM, 'HL_SLACK_API_APP_ID': op.APP, 'HL_SLACK_BOT_USER_ID': 'test-bot',
           'HL_MAIL_BACKEND': 'smtp', 'HL_SLACK_EMAIL_LINK_ENABLED': 'true'}
    files = ['smtp_username', 'smtp_password', 'slack_client_id', 'slack_client_secret', 'slack_bot_token', 'slack_edge_key']
    container = {'Env': [f'{key}={value}' for key, value in env.items()],
                 'Secrets': [{'File': {'Name': name}} for name in files]}
    owner = {'bot_user_id': 'test-bot'}
    op.verify_slack_core_config(container, owner, email_link=True)
    if override in env:
        container['Env'].remove(f'{override}={env[override]}')
    else:
        container['Secrets'].remove({'File': {'Name': override}})
    with pytest.raises(RuntimeError):
        op.verify_slack_core_config(container, owner, email_link=True)


def test_core_rollout_rejects_unrecognized_running_image(monkeypatch):
    monkeypatch.setattr(op, 'core_container', lambda: {'Image': 'unrecognized'})
    with pytest.raises(RuntimeError, match='unrecognized ola42test image'):
        op.upgrade_core(None, {}, {}, {}, {}, op.SLACK_ADMIN_IMAGE, op.SLACK_ADMIN_BUILD)


@pytest.mark.parametrize(('old_auth', 'lookup', 'message'), [
    ({'ok': True}, None, 'previous Bot token has not been revoked'),
    ({'ok': False, 'error': 'token_revoked'}, {'error': 'missing_scope'}, 'cannot resolve the approved member'),
])
def test_bot_rotation_rejects_unverified_replacement_before_mutating(monkeypatch, tmp_path, old_auth, lookup, message):
    monkeypatch.setattr(op, 'ROOT', tmp_path)
    monkeypatch.setattr(op, 'STATE', tmp_path)
    monkeypatch.setattr(op, 'verify_admin_core', lambda *args: None)
    monkeypatch.setattr(op.helpers, 'decrypt', lambda *args: {'bot_token': 'xoxb-test-replacement'})
    monkeypatch.setattr(op, 'slack_api', lambda *args: old_auth)
    monkeypatch.setattr(op, 'member_lookup', lambda *args: {'lookup_by_email': lookup})
    monkeypatch.setattr(op, 'command', lambda *args, **kwargs: pytest.fail('unexpected Docker mutation'))
    with pytest.raises(RuntimeError, match=message):
        op.replace_bot_token(None, {}, {}, {'slack_bot_token': 'xoxb-test-previous'}, {})


def test_revocation_retry_leaves_the_replacement_token_alone(monkeypatch, tmp_path):
    monkeypatch.setattr(op, 'STATE', tmp_path)
    monkeypatch.setattr(op, 'slack_identity', lambda token: 'approved-bot')
    receipts = iter([{'ok': True}, {'ok': True, 'revoked': True}, {'ok': False, 'error': 'token_revoked'}])

    def api(token, method, params):
        assert token == 'xoxb-test-previous'
        return next(receipts)

    monkeypatch.setattr(op, 'slack_api', api)
    op.revoke_previous_bot_token({'bot_user_id': 'approved-bot'}, {'slack_bot_token': 'xoxb-test-previous'})
    op.revoke_previous_bot_token({'bot_user_id': 'approved-bot'}, {'slack_bot_token': 'xoxb-test-replacement'})


def test_admin_rollout_checks_source_before_any_mutation(monkeypatch, tmp_path):
    monkeypatch.setattr(op, 'STATE', tmp_path)
    monkeypatch.setattr(op, 'core_container', lambda: {'Image': op.SLACK_EMAIL_IMAGE})
    monkeypatch.setattr(op, 'verify_slack_core_config', lambda *args, **kwargs: None)
    monkeypatch.setattr(op, 'owner_binding', lambda *args: 'owner')
    monkeypatch.setattr(op, 'core_query', lambda *args: op.SLACK_ADMIN_REVISION)
    monkeypatch.setattr(op, 'command', lambda *args, **kwargs: pytest.fail('unexpected mutation'))
    with pytest.raises(RuntimeError, match='pinned Slack CI candidate'):
        op.upgrade_core(None, {}, {}, {}, {}, op.SLACK_ADMIN_IMAGE, op.SLACK_EMAIL_BUILD)
    with pytest.raises(RuntimeError, match='Unexpected ola42test schema revision'):
        op.upgrade_core(None, {}, {}, {}, {}, op.SLACK_ADMIN_IMAGE, op.SLACK_ADMIN_BUILD)
    assert not list(tmp_path.iterdir())


def test_scoped_helpers_prevent_pruning_and_shared_mutations(monkeypatch, tmp_path):
    shutil.copytree(ROOT / 'bin', tmp_path / 'bin')
    monkeypatch.setattr(op, 'ROOT', tmp_path)
    op.scoped_helpers()
    assert 'prune' not in (tmp_path / 'bin/_disk.sh').read_text()
    assert 'image rm' not in (tmp_path / 'bin/_disk.sh').read_text()
    binpath = tmp_path / 'fakebin'
    binpath.mkdir()
    docker = binpath / 'docker'
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\n')
    docker.chmod(0o755)
    import os
    env = {**os.environ, 'PATH': str(binpath) + ':' + os.environ['PATH']}
    result = subprocess.run(['bash', str(tmp_path / 'bin/secrets.sh'), 'org', 'sandbox'], env=env, capture_output=True, check=False)
    assert result.returncode != 0 and not result.stdout
    result = subprocess.run(['bash', str(tmp_path / 'bin/secrets.sh'), 'shared'], env=env, capture_output=True, check=True)
    assert not result.stdout


@pytest.mark.parametrize('failure', [None, 'worker_memory', 'worker_disk', 'manager_memory', 'manager_disk', 'pg_limit'])
def test_live_preflight_fails_closed_when_capacity_is_insufficient(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(op, 'STATE', tmp_path / 'absent')
    monkeypatch.setattr(op.helpers, 'service_versions', lambda: {'existing_core': 1})
    manager_mb = 500 if failure == 'manager_memory' else 800
    monkeypatch.setattr(op, 'Path', lambda _: SimpleNamespace(read_text=lambda: f'MemAvailable: {manager_mb * 1024} kB'))
    node = {'Description': {'Hostname': 'worker'}, 'Spec': {'Role': 'worker', 'Availability': 'active',
             'Labels': {'landlock': 'true'}}, 'Status': {'State': 'ready', 'Addr': '127.0.0.1'}}
    def command(args, **kwargs):
        if args[:3] == ['docker', 'service', 'ls']: return 'service-1'
        if args[:3] == ['docker', 'service', 'inspect']: return json.dumps([{'Spec': {'Name': 'existing_core'}}])
        if args[:3] == ['docker', 'node', 'ls']: return 'node-1'
        if args[:3] == ['docker', 'node', 'inspect']: return json.dumps([node])
        if args[0] == 'ssh':
            disk = (4 if failure == 'worker_disk' else 10) * 1024**2
            mem = (2000 if failure == 'worker_memory' else 4000) * 1024
            return f'/dev/disk 99999999 1000 {disk} 10% /\n{mem}\n'
        if args[0] == 'df':
            disk = (4 if failure == 'manager_disk' else 10) * 1024**2
            return f'Filesystem Size Used Avail\n/dev/disk 99999999 1000 {disk} 10% /\n'
        if args[0] == 'psql': return '40' if failure == 'pg_limit' else '250'
        pytest.fail(str(args))
    monkeypatch.setattr(op, 'command', command)
    cfg = SimpleNamespace(node_ssh_key_path=Path('/unused'), node_known_hosts_path=Path('/unused'),
                          node_ssh_user='operator', pg_admin_url='postgresql://unused')
    if failure:
        with pytest.raises(RuntimeError): op.preflight(cfg)
    else:
        assert op.preflight(cfg) == {'node': 'worker', 'address': '127.0.0.1'}
