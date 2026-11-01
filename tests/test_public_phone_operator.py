"""Public org provisioning must not adopt someone else's resources or old replicas."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('public_operator', ROOT / '.github/scripts/public-phone-operator.py')
op = importlib.util.module_from_spec(spec)
spec.loader.exec_module(op)
IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:' + 'a' * 64
FIELDS = {'pg_password': 'new-random-db-key', 'jwt_secret': 'new-random-signing-key'}


@pytest.fixture
def occupancy(monkeypatch, tmp_path):
    monkeypatch.setattr(op, 'OWNERSHIP_DIR', tmp_path / 'ownership')
    state = {'database': None, 'role': None, 'privileged': None, 'services': {}, 'secrets': []}
    calls = []
    monkeypatch.setattr(op, 'service_versions', lambda: state['services'])
    def command(args, **kwargs):
        calls.append(args)
        if args[:2] == ['psql', '-At']:
            assert args[args.index('-d') + 1] == 'postgresql://admin/db'
            assert 'PGDATABASE' not in kwargs['env']
            return json.dumps({k: state[k] for k in ('database', 'role', 'privileged')})
        if args[:3] == ['docker', 'secret', 'ls']:
            return '\n'.join(state['secrets'])
        if args[:3] == ['docker', 'service', 'inspect']:
            return json.dumps([{'Spec': {'TaskTemplate': {'ContainerSpec': {'Image': state.get('image', IMAGE)}}}}])
        if args[0] == 'psql':
            if kwargs['env']['PGPASSWORD'] != FIELDS['pg_password']:
                raise RuntimeError('authentication failed')
            return '1'
        pytest.fail(str(args))
    monkeypatch.setattr(op, 'command', command)
    cfg = SimpleNamespace(pg_admin_url='postgresql://admin/db', pg_host='pg', pg_port='5432')
    return cfg, state, calls


@pytest.mark.parametrize('occupied', ['database', 'role', 'services', 'secrets'])
def test_first_attempt_refuses_each_occupied_namespace_without_creating_ownership(occupancy, occupied):
    cfg, state, _ = occupancy
    state[occupied] = {'stevinus_core': 1} if occupied == 'services' else ['stevinus_pg_password'] if occupied == 'secrets' else 'stevinus'
    with pytest.raises(RuntimeError, match='occupied'):
        op.ownership_guard(cfg, ROOT, 'stevinus', IMAGE, FIELDS)
    assert not list(op.OWNERSHIP_DIR.glob('*.json'))


def test_resume_requires_original_secret_identity_and_scoped_role(occupancy):
    cfg, state, calls = occupancy
    op.ownership_guard(cfg, ROOT, 'stevinus', IMAGE, FIELDS)
    state.update(database='stevinus', role='stevinus', privileged=False, services={'stevinus_core': 1})
    op.ownership_guard(cfg, ROOT, 'stevinus', IMAGE, FIELDS)
    assert any(a[:2] == ['psql', '-h'] for a in calls)
    with pytest.raises(RuntimeError, match='ownership record'):
        op.ownership_guard(cfg, ROOT, 'stevinus', IMAGE, {**FIELDS, 'jwt_secret': 'another-key'})
    state['privileged'] = True
    with pytest.raises(RuntimeError, match='isolated ownership'):
        op.ownership_guard(cfg, ROOT, 'stevinus', IMAGE, FIELDS)


def test_inspection_failure_cannot_be_interpreted_as_fresh_namespace(occupancy, monkeypatch):
    cfg, _, _ = occupancy
    def failed(): raise RuntimeError('Docker unavailable')
    monkeypatch.setattr(op, 'service_versions', failed)
    with pytest.raises(RuntimeError, match='unavailable'):
        op.ownership_guard(cfg, ROOT, 'stevinus', IMAGE, FIELDS)
    assert not list(op.OWNERSHIP_DIR.glob('*.json'))


@pytest.mark.parametrize('bad', ['old_image', 'old_config', 'not_running', 'missing_replica', 'rollback'])
def test_router_cannot_report_success_from_old_or_incomplete_tasks(monkeypatch, bad):
    service = {'Spec': {'TaskTemplate': {'ContainerSpec': {'Image': IMAGE}}, 'Mode': {'Replicated': {'Replicas': 2}}}, 'UpdateStatus': {'State': 'completed'}}
    task = {'Status': {'State': 'running'}, 'Spec': {'ContainerSpec': {'Image': IMAGE, 'Configs': [{'ConfigName': 'publicsip_public_sip_hash'}]}}}
    if bad == 'old_image': task['Spec']['ContainerSpec']['Image'] = 'old'
    if bad == 'old_config': task['Spec']['ContainerSpec']['Configs'][0]['ConfigName'] = 'old'
    if bad == 'not_running': task['Status']['State'] = 'starting'
    if bad == 'rollback': service['UpdateStatus']['State'] = 'rollback_completed'
    def command(args, **kwargs):
        if args[:3] == ['docker', 'service', 'inspect']: return json.dumps([service])
        if args[:3] == ['docker', 'service', 'ps']: return 'task1' if bad == 'missing_replica' else 'task1\ntask2'
        return json.dumps([task] * (1 if bad == 'missing_replica' else 2))
    monkeypatch.setattr(op, 'command', command)
    monkeypatch.setattr(op.time, 'sleep', lambda _: None)
    with pytest.raises(RuntimeError):
        op.verify_tasks('publicsip_router', IMAGE, config_name='publicsip_public_sip_hash', replicas=2)


@pytest.mark.parametrize('org,number', [('stevinhk', '+852800938093'), ('stevinus', '+19782051112')])
def test_actual_renderer_provides_independent_public_phone_contract(org, number):
    raw = subprocess.check_output([sys.executable, 'bin/render.py', org, IMAGE], cwd=ROOT)
    spec = json.loads(raw)
    env = spec['services']['core']['environment']
    assert env['HL_ORG'] == env['HL_TENANT_ID'] == env['HL_PG_USER'] == org
    assert env['HL_PG_DBNAME'] == 'hl_' + org
    assert env['HL_PHONE_NUMBER'] == number
    assert env['HL_PHONE_ACCESS_MODE'] == 'public'
    assert env['HL_AUTH_ENABLED'] == env['HL_PHONE_SIP_ENABLED'] == 'true'
    assert env['HL_PHONE_VERIFICATION_ENABLED'] == 'false'
    assert env['HL_REALTIME_AUDIO_RECORDING_ENABLED'] == 'true'
    assert env['HL_PHONE_LIVE_MAX_SECONDS'] == '600'
    assert env['HL_CODE_EXEC_ENABLED'] == env['HL_WA_ENABLED'] == 'false'
    mounted = spec['services']['core']['secrets']
    assert {'source': org + '_pg_password', 'target': 'pg_password'} in mounted
    assert {'source': org + '_jwt_secret', 'target': 'jwt_secret'} in mounted
    assert not any(s['source'].startswith('acme_') for s in mounted)


def test_router_has_only_signing_secret_and_no_call_control_or_database_credentials():
    spec = op.router_spec(ROOT, IMAGE)
    service = spec['services']['router']
    assert service['secrets'] == [{'source': 'acme_phone_sip_webhook_secret', 'target': 'phone_sip_webhook_secret'}]
    assert service['read_only'] and service['deploy']['replicas'] == 2
    assert 'data' not in service['networks']
    assert not service.get('volumes')


@pytest.mark.parametrize('failure', [None, 'signature', 'route_logs', 'cross_database'])
def test_live_probe_never_admits_calls_and_requires_signature_route_and_isolation_proof(monkeypatch, failure):
    import base64
    from urllib.error import HTTPError
    seen = []
    class Opener:
        def open(self, request, timeout):
            seen.append(request)
            payload = json.loads(request.data)
            if 'data' in payload:
                assert not any(h['name'] == 'x-hl-admission' for h in payload['data']['sip_headers'])
            signed = request.has_header('Webhook-signature')
            status = 401 if not signed else 502 if '://sip.' in request.full_url else 422
            if failure == 'signature' and signed: status = 401
            raise HTTPError(request.full_url, status, '', {}, None)
    monkeypatch.setattr(op.urllib.request, 'build_opener', lambda _: Opener())
    def command(args, **kwargs):
        if args[0] == 'docker':
            return '' if failure == 'route_logs' else '\n'.join(
                'org=' + org + ' status=422' for org in ('acme', 'stevinhk', 'stevinus'))
        return 't|t' if failure == 'cross_database' else 'f|f'
    monkeypatch.setattr(op, 'command', command)
    cfg = SimpleNamespace(pg_admin_url='postgresql://admin/db')
    secret = 'whsec_' + base64.b64encode(b'fixture-signing-key').decode()
    if failure:
        with pytest.raises(RuntimeError): op.verify_routes(cfg, secret)
    else:
        op.verify_routes(cfg, secret)
        assert len(seen) == 10
