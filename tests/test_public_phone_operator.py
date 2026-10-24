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
    assert env['HL_PHONE_VERIFICATION_ENABLED'] == env['HL_REALTIME_AUDIO_RECORDING_ENABLED'] == 'false'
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


@pytest.fixture
def upgrade_case(monkeypatch):
    import copy
    import io
    old = 'ghcr.io/seekmi-technologies/hidden-layer:old@sha256:' + 'b' * 64
    env = {'HL_ORG': 'stevinhk', 'HL_TENANT_ID': 'stevinhk', 'HL_PG_USER': 'stevinhk',
           'HL_PG_DBNAME': 'hl_stevinhk', 'HL_PG_HOST': 'pg', 'HL_PG_PORT': '5432',
           'HL_PHONE_ACCESS_MODE': 'public', 'HL_PHONE_LIVE_MAX_SECONDS': '600'}
    service = {'Version': {'Index': 123}, 'Spec': {'Name': 'stevinhk_core', 'Mode': {'Replicated': {'Replicas': 1}},
                       'TaskTemplate': {'ContainerSpec': {'Image': old,
                           'Env': [k + '=' + v for k, v in env.items()],
                           'Secrets': [{'SecretName': 'retained'}]}}}}
    state = {'active': '0', 'plan': 'pending=0 downtime=0 head=abc123',
             'candidate_build': 'c' * 40, 'healthy': True, 'updates': [], 'verified': []}
    original = copy.deepcopy(service['Spec'])
    class FenceProcess:
        def __init__(self, args, **kwargs):
            assert args[:2] == ['psql', '-XqAt']
            assert kwargs['env']['PGPASSWORD'] == FIELDS['pg_password']
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(state['active'] + '\n' + 'fenced\n' * 100)
            self.returncode = None
            state['fence_proc'] = self
        def poll(self): return self.returncode
        def communicate(self, text=None, timeout=None):
            assert 'LOCK TABLE public_phone_calls IN SHARE MODE' in self.stdin.getvalue()
            assert text == 'ROLLBACK;\n'
            self.returncode = 0
            return '', ''
    monkeypatch.setattr(op.subprocess, 'Popen', FenceProcess)
    monkeypatch.setenv('HL_FLEET_LOCK_HELD', '1')
    monkeypatch.setattr(op, 'service_versions', lambda: {'stevinhk_core': 1, 'acme_core': 9})
    monkeypatch.setattr(op.time, 'sleep', lambda _: None)
    def command(args, **kwargs):
        if args[:3] == ['docker', 'service', 'inspect']:
            return json.dumps([service])
        if args[0] == 'psql':
            assert kwargs['env']['PGPASSWORD'] == FIELDS['pg_password']
            return state['active']
        if args[:3] == ['docker', 'run', '--rm']:
            if args[-1] == 'db-plan':
                assert kwargs['env']['HL_PG_PASSWORD'] == FIELDS['pg_password']
                assert FIELDS['pg_password'] not in ' '.join(args)
                if state.get('arriving_call'): state['active'] = '1'
                return state['plan']
            return state['candidate_build']
        pytest.fail(str(args))
    def update(cfg, org, inspected, image):
        assert org == 'stevinhk' and inspected['Version']['Index'] == service['Version']['Index']
        state['updates'].append(image)
        service['Spec']['TaskTemplate']['ContainerSpec']['Image'] = image
        service['Version']['Index'] += 1
        if image == IMAGE and state.get('lose_fence'):
            state['fence_proc'].stdout = io.StringIO('unfenced\n' * 100)
    monkeypatch.setattr(op, 'update_service_image', update)
    def verify(name, image, **kwargs):
        state['verified'].append((name, image, kwargs))
    monkeypatch.setattr(op, 'command', command)
    monkeypatch.setattr(op, 'verify_tasks', verify)
    monkeypatch.setattr(op, 'public_json', lambda org, path:
        {'status': 'ready'} if path == 'readyz' else
        {'build': 'c' * 40 if state['healthy'] else 'wrong'})
    cfg = SimpleNamespace(pg_host='pg', pg_port='5432')
    return cfg, state, service, original, old


def test_upgrade_changes_only_the_target_image_and_keeps_its_full_spec(upgrade_case):
    cfg, state, service, original, old = upgrade_case
    op.upgrade_public(cfg, 'stevinhk', IMAGE, 'c' * 40, old, FIELDS)
    assert state['updates'] == [IMAGE]
    after = json.loads(json.dumps(service['Spec']))
    after['TaskTemplate']['ContainerSpec']['Image'] = old
    assert after == original


@pytest.mark.parametrize('failure', ['active', 'arriving_call', 'changed_image', 'pending', 'build', 'scope', 'lock'])
def test_upgrade_fails_before_mutation_when_preflight_cannot_prove_safety(upgrade_case, monkeypatch, failure):
    cfg, state, service, _original, old = upgrade_case
    org = 'stevinhk'
    if failure == 'active': state['active'] = '1'
    if failure == 'arriving_call': state['arriving_call'] = True
    if failure == 'changed_image': service['Spec']['TaskTemplate']['ContainerSpec']['Image'] = 'changed'
    if failure == 'pending': state['plan'] = 'pending=1 downtime=0 head=abc123'
    if failure == 'build': state['candidate_build'] = 'd' * 40
    if failure == 'scope': org = 'acme'
    if failure == 'lock': monkeypatch.delenv('HL_FLEET_LOCK_HELD')
    with pytest.raises(RuntimeError):
        op.upgrade_public(cfg, org, IMAGE, 'c' * 40, old, FIELDS)
    assert state['updates'] == []


def test_upgrade_restores_the_prior_image_if_candidate_health_cannot_be_verified(upgrade_case, monkeypatch):
    cfg, state, _service, _original, old = upgrade_case
    state['healthy'] = False
    # Advance the bounded readiness window without a wall-clock wait.
    clock = iter(range(0, 10000, 40))
    monkeypatch.setattr(op.time, 'monotonic', lambda: next(clock))
    with pytest.raises(RuntimeError, match='readiness'):
        op.upgrade_public(cfg, 'stevinhk', IMAGE, 'c' * 40, old, FIELDS)
    assert state['updates'] == [IMAGE, old]
    assert state['verified'][-1] == ('stevinhk_core', old, {'restored': True})


def test_a_lost_admission_fence_prevents_a_blind_rollback_over_new_callers(upgrade_case):
    cfg, state, _service, _original, old = upgrade_case
    state['lose_fence'] = True
    with pytest.raises(RuntimeError, match='fence was lost'):
        op.upgrade_public(cfg, 'stevinhk', IMAGE, 'c' * 40, old, FIELDS)
    assert state['updates'] == [IMAGE]


def test_probe_uses_the_exact_worker_task_and_its_secret_shim(upgrade_case, monkeypatch):
    cfg, state, service, _original, _old = upgrade_case
    service['Spec']['TaskTemplate']['ContainerSpec'].update(Image=IMAGE, Command=['/bin/sh', '/hl-entry.sh'])
    cfg.node_ssh_key_path, cfg.node_known_hosts_path, cfg.node_ssh_user = '/key', '/known', 'root'
    real_command = op.command
    def command(args, **kwargs):
        if args[:3] == ['docker', 'service', 'ps']: return 'task'
        if args[:4] == ['docker', 'inspect', '--type', 'task']:
            return json.dumps([{'Status': {'State': 'running', 'ContainerStatus': {'ContainerID': 'f' * 64}},
                                'Spec': service['Spec']['TaskTemplate'], 'NodeID': 'node'}])
        if args[:3] == ['docker', 'node', 'inspect']:
            return json.dumps([{'Status': {'Addr': '192.0.2.1'}}])
        return real_command(args, **kwargs)
    def run(args, **kwargs):
        assert args[0] == 'ssh' and 'root@192.0.2.1' in args
        assert args[-1] == 'docker exec -i ' + 'f' * 64 + ' /bin/sh /hl-entry.sh python -'
        compile(kwargs['input'], 'probe-public-phone.py', 'exec')
        return SimpleNamespace(returncode=0, stdout=json.dumps({'org': 'stevinhk', 'synthetic_admissions': 11}))
    monkeypatch.setattr(op, 'command', command)
    monkeypatch.setattr(op.subprocess, 'run', run)
    op.probe_public(cfg, ROOT, 'stevinhk', IMAGE, 'c' * 40, FIELDS)


def test_probe_refuses_an_image_other_than_the_deployed_reviewed_build(upgrade_case):
    cfg, _state, _service, _original, _old = upgrade_case
    with pytest.raises(RuntimeError, match='exact deployed candidate'):
        op.probe_public(cfg, ROOT, 'stevinhk', IMAGE, 'c' * 40, FIELDS)


def test_admission_probe_sends_the_required_signed_inbound_form(monkeypatch):
    import io
    import urllib.parse
    spec = importlib.util.spec_from_file_location('admission_probe', ROOT / '.github/scripts/probe-public-phone.py')
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    class Validator:
        def __init__(self, token): assert token == 'fixture-token'
        def compute_signature(self, url, params):
            assert url == 'https://stevinhk.hl.olatech.ai/api/phone/incoming'
            assert params['Direction'] == 'inbound'
            return 'signed'
    monkeypatch.setitem(sys.modules, 'twilio.request_validator', SimpleNamespace(RequestValidator=Validator))
    def open_request(request, timeout):
        form = urllib.parse.parse_qs(request.data.decode(), keep_blank_values=True)
        assert form['Direction'] == ['inbound'] and form['From'] == ['anonymous']
        assert request.get_header('X-twilio-signature') == 'signed'
        return io.BytesIO(b'<Response><Dial timeLimit="600"><Sip>sip:test?x-hl-org=stevinhk&amp;x-hl-admission=capability</Sip></Dial></Response>')
    monkeypatch.setattr(probe.urllib.request, 'urlopen', open_request)
    settings = SimpleNamespace(twilio_account_sid='AC'+'a'*32, phone_number='+852800938093',
        phone_public_origin='https://stevinhk.hl.olatech.ai', twilio_auth_token='fixture-token', org='stevinhk')
    assert probe.admit(settings, 'CA'+'b'*32, 'anonymous') == 'capability'


def test_probe_grants_preserve_actual_reads_and_deny_every_other_permission():
    spec = importlib.util.spec_from_file_location('grant_probe', ROOT / '.github/scripts/probe-public-phone.py')
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    actual = {'agent:use': 'allow', 'data:read': 'own', 'memory:recall': 'own',
              'data:write': 'all', 'tasks:write': 'all', 'resources:write': 'allow',
              'packages:install': 'allow', 'artifacts:write': 'all'}
    denied = {key: 'none' if ':' in key and key.split(':')[0] in {'data','tasks','memory','artifacts'}
              else 'deny' for key in actual}
    original = dict(actual)
    grant_source = probe.ReadOnlyGrants(SimpleNamespace(grants=lambda role: actual), denied)
    result = grant_source.grants('member')
    assert {k: result[k] for k in ('agent:use','data:read','memory:recall')} == {
        'agent:use':'allow','data:read':'own','memory:recall':'own'}
    assert all(result[k] == denied[k] for k in actual if k not in {'agent:use','data:read','memory:recall'})
    assert actual == original


def test_spec_diagnostics_report_paths_and_order_without_leaking_values():
    before = {'TaskTemplate': {'ContainerSpec': {'Env': ['KEY=secret-a','OTHER=secret-b']}}}
    after = {'TaskTemplate': {'ContainerSpec': {'Env': ['OTHER=secret-b','KEY=secret-a']}}}
    changes = op.spec_differences(before, after)
    assert changes == [{'path':'TaskTemplate.ContainerSpec.Env', 'kind':'order_only'}]
    assert 'secret' not in json.dumps(changes)
    after['TaskTemplate']['ContainerSpec']['Env'] = ['KEY=secret-new']
    assert op.spec_differences(before, after) == [{'path':'TaskTemplate.ContainerSpec.Env','kind':'changed'}]


def test_engine_update_preserves_the_entire_original_spec_with_version_cas(monkeypatch):
    import copy
    import base64
    inspected = {'Version': {'Index': 123}, 'Spec': {'Name': 'stevinhk_core',
        'TaskTemplate': {'ContainerSpec': {'Image': 'old', 'StopGracePeriod': 10000000000,
            'DNSConfig': {'Nameservers': ['192.0.2.1']}, 'Env': ['KEY=private']},
            'RestartPolicy': {'Delay': 5000000000}}, 'Networks': [{'Target':'kept'}]}}
    original = copy.deepcopy(inspected)
    monkeypatch.setattr(op, 'command', lambda args, **kw: 'unix:///var/run/docker.sock\n')
    monkeypatch.delenv('DOCKER_HOST', raising=False)
    requests = []
    class Conn:
        def request(self, method, path, body, headers): requests.append((method,path,body,headers))
        def getresponse(self):
            return SimpleNamespace(status=200, read=lambda limit: b'{"ApiVersion":"1.47"}' if len(requests)==1 else b'{}')
        def close(self): pass
    monkeypatch.setattr(op, 'LocalDockerConnection', Conn)
    cfg = SimpleNamespace(ghcr_user='fixture-user', ghcr_token='fixture-secret')
    op.update_service_image(cfg, 'stevinhk', inspected, IMAGE)
    method, path, body, headers = requests[1]
    assert method == 'POST' and path == '/v1.47/services/stevinhk_core/update?version=123'
    expected = copy.deepcopy(original['Spec'])
    expected['TaskTemplate']['ContainerSpec']['Image'] = IMAGE
    assert json.loads(body) == expected and inspected == original
    assert json.loads(base64.urlsafe_b64decode(headers['X-Registry-Auth'])) == {
        'username':'fixture-user','password':'fixture-secret','serveraddress':'ghcr.io'}


def test_engine_error_does_not_expose_response_or_credentials(monkeypatch):
    class Conn:
        def request(self, *args, **kw): pass
        def getresponse(self):
            def unread(limit): pytest.fail('Definitive error bodies must not be read')
            return SimpleNamespace(status=409, read=unread)
        def close(self): pass
    monkeypatch.setattr(op, 'LocalDockerConnection', Conn)
    with pytest.raises(RuntimeError, match=r'^Docker Engine API failed \(HTTP 409\)$'):
        op.docker_api('POST','/services/test/update',body={},registry={'password':'private-secret'})


@pytest.mark.parametrize('endpoint', ['tcp://remote:2375', 'unix:///other.sock'])
def test_engine_update_refuses_a_different_docker_endpoint(monkeypatch, endpoint):
    monkeypatch.setattr(op, 'command', lambda args, **kw: endpoint)
    service = {'Spec': {'Name':'stevinhk_core'}}
    with pytest.raises(RuntimeError, match='local Docker socket'):
        op.update_service_image(None, 'stevinhk', service, IMAGE)


def test_uncertain_post_while_old_image_is_visible_is_fenced_by_a_baseline_cas(upgrade_case, monkeypatch):
    cfg, state, _service, _original, old = upgrade_case
    update = op.update_service_image
    pending = {}
    def uncertain(cfg, org, service, image):
        if image == IMAGE:
            pending['version'] = service['Version']['Index']
            raise op.DockerUpdateUncertain('original POST may still be in flight')
        update(cfg, org, service, image)
    monkeypatch.setattr(op, 'update_service_image', uncertain)
    with pytest.raises(op.DockerUpdateUncertain):
        op.upgrade_public(cfg, 'stevinhk', IMAGE, 'c' * 40, old, FIELDS)
    assert state['updates'] == [old]
    assert _service['Version']['Index'] > pending['version']
    assert state['verified'][-1] == ('stevinhk_core', old, {'restored': True})


def test_ambiguous_engine_response_rolls_back_an_applied_candidate_with_fresh_cas(upgrade_case, monkeypatch):
    cfg, state, _service, _original, old = upgrade_case
    update = op.update_service_image
    def ambiguous(cfg, org, service, image):
        update(cfg, org, service, image)
        if image == IMAGE: raise op.DockerUpdateUncertain('connection interrupted after server accepted update')
    monkeypatch.setattr(op, 'update_service_image', ambiguous)
    with pytest.raises(op.DockerUpdateUncertain):
        op.upgrade_public(cfg, 'stevinhk', IMAGE, 'c' * 40, old, FIELDS)
    assert state['updates'] == [IMAGE, old]


def test_rollback_refuses_to_overwrite_an_unexpected_concurrent_image(upgrade_case, monkeypatch):
    cfg, state, service, _original, old = upgrade_case
    def concurrent(*args):
        service['Spec']['TaskTemplate']['ContainerSpec']['Image'] = 'someone-elses-image'
        raise op.DockerUpdateUncertain('conflict')
    monkeypatch.setattr(op, 'update_service_image', concurrent)
    with pytest.raises(RuntimeError, match='changed concurrently'):
        op.upgrade_public(cfg, 'stevinhk', IMAGE, 'c' * 40, old, FIELDS)
    assert state['updates'] == []


def test_rejected_initial_cas_does_not_roll_back_another_writers_same_candidate(upgrade_case, monkeypatch):
    cfg, state, service, _original, old = upgrade_case
    def rejected(cfg, org, inspected, image):
        service['Spec']['TaskTemplate']['ContainerSpec']['Image'] = IMAGE
        service['Version']['Index'] += 1
        raise op.DockerAPIError(409)
    monkeypatch.setattr(op, 'update_service_image', rejected)
    with pytest.raises(op.DockerAPIError, match='409'):
        op.upgrade_public(cfg, 'stevinhk', IMAGE, 'c' * 40, old, FIELDS)
    assert service['Spec']['TaskTemplate']['ContainerSpec']['Image'] == IMAGE
    assert state['updates'] == [] and state['verified'] == []


def test_recovery_waits_for_an_automatic_rollback_to_finish(monkeypatch):
    states = iter(['rollback_started', 'rollback_completed'])
    seen = []
    def command(args, **kwargs):
        if args[:3] == ['docker','service','inspect']:
            state = next(states); seen.append(state)
            return json.dumps([{'Spec': {'TaskTemplate': {'ContainerSpec': {'Image': IMAGE}},
                'Mode': {'Replicated': {'Replicas': 1}}}, 'UpdateStatus': {'State':state}}])
        if args[:3] == ['docker','service','ps']: return 'task'
        return json.dumps([{'Spec': {'ContainerSpec': {'Image': IMAGE}}, 'Status': {'State':'running'}}])
    monkeypatch.setattr(op, 'command', command)
    monkeypatch.setattr(op.time, 'sleep', lambda _: None)
    op.verify_tasks('stevinhk_core', IMAGE, restored=True)
    assert seen == ['rollback_started','rollback_completed']


def test_pre_post_engine_failure_cannot_roll_back_another_writers_candidate(upgrade_case, monkeypatch):
    cfg, state, service, _original, old = upgrade_case
    def before_post(*args):
        service['Spec']['TaskTemplate']['ContainerSpec']['Image'] = IMAGE
        service['Version']['Index'] += 1
        raise op.DockerAPIError(500)  # failure of a read, before mutation POST was attempted
    monkeypatch.setattr(op, 'update_service_image', before_post)
    with pytest.raises(op.DockerAPIError, match='500'):
        op.upgrade_public(cfg, 'stevinhk', IMAGE, 'c' * 40, old, FIELDS)
    assert state['updates'] == [] and state['verified'] == []


@pytest.mark.parametrize('phase', ['GET', 'POST'])
def test_only_a_mutation_post_failure_is_classified_as_uncertain(monkeypatch, phase):
    monkeypatch.setattr(op, 'command', lambda args, **kw: 'unix:///var/run/docker.sock')
    monkeypatch.delenv('DOCKER_HOST', raising=False)
    def api(method, path, **kwargs):
        if method == phase: raise op.DockerAPIError(500)
        return {'ApiVersion':'1.47'}
    monkeypatch.setattr(op, 'docker_api', api)
    service = {'Version': {'Index':123}, 'Spec': {'Name':'stevinhk_core',
        'TaskTemplate': {'ContainerSpec': {'Image':'old'}}}}
    expected = op.DockerAPIError if phase == 'GET' else op.DockerUpdateUncertain
    with pytest.raises(expected):
        op.update_service_image(SimpleNamespace(ghcr_user='u',ghcr_token='s'), 'stevinhk', service, IMAGE)
