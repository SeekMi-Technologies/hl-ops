"""One isolated OLA-42 deployment, executed in a disposable host-bind bundle.

No main checkout, fleet bot registry, shared edge or existing org is rewritten.
Only SOPS ciphertext and non-secret ownership metadata persist between invocations.
"""
from __future__ import annotations

import argparse
import dataclasses
import fcntl
import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE = Path('/opt/hl-fleet/slack-acceptance/ola42test')
sys.path.insert(0, str(ROOT / 'services/slack-acceptance'))
from stack import (
    APP,
    BUILD,
    CLIENT,
    CORE_IMAGE,
    EDGE_IMAGE,
    INTERACTION_RULE,
    ORG,
    PG_IMAGE,
    PREVIOUS_RULE,
    ROUTER_LABEL,
    STACK,
    TEAM,
    stack,
)

spec = importlib.util.spec_from_file_location('phone_helpers', ROOT / '.github/scripts/public-phone-operator.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
command = helpers.command
ALLOWED = {ORG + '_core', STACK + '_edge', STACK + '_route-db'}
SLACK_EMAIL_BUILD = '1e73ffe9521eeb9609518da4ddcfda49bf6e525e'
SLACK_EMAIL_IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:db464a7fcb5b19ce19a1d1b404f2d5eb1be64f1dcd3955fcfb18b1434d47dedd'
SLACK_EMAIL_REVISION = 'e8b59f54d3c1'
SLACK_ADMIN_BUILD = '03dd6e90eedbf8bfcd739ffd95dc47e3b1006d06'
SLACK_ADMIN_IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:08e41a6d5fe50eb24fac45f02cf0b448156ade95ffd96a239acb5449163e91ed'
SLACK_ADMIN_REVISION = 'a91d73c524b0'
SLACK_PREVIOUS_CARDS_BUILD = '7e46ff1208586df34af9b0740f7bb1de006ab4c2'
SLACK_CARDS_BUILD = 'a4afcd8ee0cce1d9865241d11a8f20799265db2f'
SLACK_PREVIOUS_CARDS_IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:bb357b6fcf195b1cc4f449425d18c8d2ac7d968a0f2294e26086309d5b6abf4b'
SLACK_CARDS_IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:bc8e903e1d24169efbfd903943bdda87ef8ebdc0c5289c4b592bb7fded6ab7ad'
SLACK_CARDS_EDGE_IMAGE = 'ghcr.io/seekmi-technologies/hl-edge@sha256:d7e1d61e37cf9aa7428bafd4eeafb45604876455c5b445f0feb3946a2688fbfd'
SLACK_PREVIOUS_RECAP_BUILD = '477da0ec9f4bd80418b155b7cbcee4712c764536'
SLACK_PREVIOUS_RECAP_IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:9d7bb0d08d26c891252737d4c4c853b360560c2de1d97d1eefe23e57202be27a'
SLACK_RECAP_BUILD = 'acfb5c6e757b854ad43647bcb108a0381ab68013'
SLACK_RECAP_IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:d9c542ce1e3e6fd6c6209a9563317db5019fd56812daa2a90f423c31306b000d'
SLACK_RECAP_ENV = 'HL_SLACK_HISTORY_CHANNELS='
SLACK_RECAP_CANARY = SLACK_RECAP_ENV + '["C0CFAGRGV9U"]'
SLACK_RECAP_CHANNEL_IDS = (
    'C0CDKHLNXEK',  # all-stevinhq
    'C0CE2S3HYG1',  # new-channel
    'C0CFAGRGV9U',  # slack-sso-test
    'C0CDZ0CSBRU',  # social
)
SLACK_RECAP_CHANNELS = SLACK_RECAP_ENV + json.dumps(SLACK_RECAP_CHANNEL_IDS, separators=(',', ':'))
SLACK_TEST_MEMBER_ID = '8ee059aef4bf4f6f856424ba6e1e9389'
SLACK_TEST_USER_ID = 'U0CGFH33D9D'
CARD_TEST_IDS = tuple(f'OLA42-S3-{action}-{SLACK_CARDS_BUILD[:8]}'
                      for action in ('CONFIRM', 'CANCEL'))
CORE_UPGRADES = {
    (SLACK_EMAIL_IMAGE, SLACK_EMAIL_BUILD): (CORE_IMAGE, BUILD, '4f134b85b6de', SLACK_EMAIL_REVISION),
    (SLACK_ADMIN_IMAGE, SLACK_ADMIN_BUILD): (SLACK_EMAIL_IMAGE, SLACK_EMAIL_BUILD, SLACK_EMAIL_REVISION, SLACK_ADMIN_REVISION),
}


def inspect(kind, ids):
    return json.loads(command(['docker', kind, 'inspect', *ids])) if ids else []


def slack_api(token, method, params):
    request = urllib.request.Request('https://slack.com/api/' + method,
        data=urllib.parse.urlencode(params).encode(), headers={'Authorization': 'Bearer ' + token})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def slack_identity(token):
    def call(method, params):
        result = slack_api(token, method, params)
        if result.get('ok') is not True:
            raise RuntimeError('Slack identity validation failed: ' + method)
        return result
    auth = call('auth.test', {})
    if auth.get('team_id') != TEAM or not auth.get('bot_id') or not re.fullmatch(r'U[A-Z0-9]+', auth.get('user_id', '')):
        raise RuntimeError('Token is not the approved workspace bot')
    user = call('users.info', {'user': auth['user_id']})['user']
    if user.get('is_bot') is not True or user.get('deleted') or user.get('profile', {}).get('api_app_id') != APP:
        raise RuntimeError('Token is not the approved Slack app')
    return auth['user_id']


def encrypt(fields, path, env):
    plain = ''.join(f'{key}={value}\n' for key, value in fields.items())
    cipher = command(['sops', '--encrypt', '--filename-override', 'secrets.plain.env',
        '--input-type', 'dotenv', '--output-type', 'dotenv', '/dev/stdin'], input=plain, env=env, cwd=ROOT)
    path.write_text(cipher)
    path.chmod(0o600)


def namespace_free(cfg):
    names = list(helpers.service_versions())
    for kind in ('secret', 'config', 'network'):
        names += command(['docker', kind, 'ls', '--format', '{{.Name}}']).splitlines()
    if any(n == STACK or n.startswith((ORG + '_', STACK + '_')) for n in names):
        raise RuntimeError('Test namespace already exists without ownership')
    query = "SELECT (SELECT count(*) FROM pg_database WHERE datname='hl_ola42test') + (SELECT count(*) FROM pg_roles WHERE rolname='ola42test');"
    if command(['psql', '-At', '-d', cfg.pg_admin_url, '-c', query]).strip() != '0':
        raise RuntimeError('Test database or role already exists without ownership')


def preflight(cfg, selected=None):
    sys.path.insert(0, str(ROOT / 'bin'))
    import render
    problem = render.pg_budget(ROOT, new_orgs=(ORG,))
    if problem:
        raise RuntimeError(problem)
    services = inspect('service', command(['docker', 'service', 'ls', '-q']).split())
    core_services = [s for s in services if s['Spec']['Name'].endswith('_core')]
    # Read running desired environments: an older org without pool pins must use
    # the renderer's conservative pre-pin defaults, not an assumed eight slots.
    live_need = 30 + sum(render._pg_core_ceiling(dict(value.split('=', 1)
        for value in s['Spec'].get('TaskTemplate', {}).get('ContainerSpec', {}).get('Env', []) if '=' in value))
        for s in core_services)
    if not any(s['Spec']['Name'] == ORG + '_core' for s in core_services):
        live_need += 8  # candidate's explicit base pins: pool4 + mem0pool3 + session1
    if not cfg.node_ssh_key_path:
        raise RuntimeError('Worker capacity inspection key is unavailable')
    nodes = inspect('node', command(['docker', 'node', 'ls', '-q']).split())
    candidates = []
    for node in nodes:
        name = node['Description']['Hostname']
        if selected and name != selected:
            continue
        if node['Spec'].get('Role') != 'worker' or node['Spec'].get('Availability') != 'active' or node['Status']['State'] != 'ready' or node['Spec'].get('Labels', {}).get('landlock') != 'true':
            continue
        ssh = ['ssh', '-i', str(cfg.node_ssh_key_path), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
               '-o', 'StrictHostKeyChecking=accept-new', '-o', 'UserKnownHostsFile=' + str(cfg.node_known_hosts_path),
               f'{cfg.node_ssh_user}@{node["Status"]["Addr"]}']
        raw = command(ssh + ["df -Pk /var/lib/docker | tail -1; awk '/MemAvailable:/ {print $2}' /proc/meminfo; docker volume ls --format '{{.Name}}'"])
        lines = raw.splitlines()
        disk_kb, mem_kb = int(lines[0].split()[3]), int(lines[1])
        if not STATE.exists() and STACK + '_routes' in lines[2:]:
            raise RuntimeError('Unowned route database volume exists')
        print(f'capacity node={name} disk_mib={disk_kb // 1024} available_memory_mib={mem_kb // 1024}', flush=True)
        # Keep >1 GiB headroom beyond the three services' combined 1792 MiB limits.
        need_mb = 1536 if ORG + '_core' in helpers.service_versions() else 3072
        if disk_kb >= 5 * 1024**2 and mem_kb >= need_mb * 1024:
            candidates.append((mem_kb, name, node['Status']['Addr']))
    if not candidates:
        raise RuntimeError('No eligible worker has sufficient live capacity')
    manager_disk = int(command(['df', '-Pk', '/opt/hl-fleet']).splitlines()[-1].split()[3])
    if manager_disk < 5 * 1024**2:
        raise RuntimeError('Manager needs at least 5 GiB free; no pruning is permitted')
    manager_mem = next(int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()
                       if line.startswith('MemAvailable:'))
    if manager_mem < 640 * 1024:
        raise RuntimeError('Manager needs 640 MiB available for schema/render one-shots')
    actual_limit = int(command(['psql', '-At', '-d', cfg.pg_admin_url, '-c', 'SHOW max_connections;']).strip())
    active_connections = command(['psql', '-At', '-d', cfg.pg_admin_url, '-c',
        "SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend';"]).strip()
    print(f'pg_capacity live_limit={actual_limit} conservative_pool_ceiling={live_need} client_connections={active_connections}', flush=True)
    if live_need > actual_limit:
        raise RuntimeError('Live Postgres connection budget cannot fit this candidate')
    chosen = max(candidates)
    return {'node': chosen[1], 'address': chosen[2]}


def prepare(cfg, env):
    if STATE.exists():
        raise RuntimeError('Prepared state exists; resume it, do not replace credentials')
    namespace_free(cfg)
    placement = preflight(cfg)
    credentials = helpers.decrypt(ROOT / 'slack-credentials.enc', env)
    if set(credentials) != {'bot_token', 'client_secret', 'signing_secret'} or any(not v or '\n' in v for v in credentials.values()):
        raise RuntimeError('Need exactly the three approved app credentials')
    bot_user = slack_identity(credentials['bot_token'])
    fields = {'jwt_secret': secrets.token_hex(32), 'pg_password': secrets.token_hex(24),
              'admin_email': 'z.yin9898@gmail.com', 'admin_password': secrets.token_urlsafe(24),
              'slack_client_id': CLIENT, 'slack_client_secret': credentials['client_secret'],
              'slack_bot_token': credentials['bot_token'], 'slack_edge_key': secrets.token_hex(32)}
    edge = {'signing_secret': credentials['signing_secret'], 'envelope_key': fields['slack_edge_key'],
            'route_db_password': secrets.token_hex(24)}
    # Atomic rename: a failed encryption does not leave a half-prepared ownership record.
    staging = STATE.with_name('preparing-' + secrets.token_hex(8))
    staging.mkdir(parents=True, mode=0o700)
    try:
        encrypt(fields, staging / 'core.enc', env)
        encrypt(edge, staging / 'edge.enc', env)
        config = (ROOT / 'services/slack-acceptance/org.toml').read_text().replace('__BOT_USER_ID__', bot_user).replace('__NODE__', placement['node'])
        (staging / 'config.toml').write_text(config)
        (staging / 'owner.json').write_text(json.dumps({**placement, 'build': BUILD, 'core_image': CORE_IMAGE,
            'bot_user_id': bot_user, 'operation_id': secrets.token_hex(16)}))
        staging.rename(STATE)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    print('Prepared encrypted isolated state; bot identity=' + bot_user)


def scoped_helpers():
    # Adapt ONLY the disposable operator bundle. Canonical fleet scripts stay intact.
    disk = ROOT / 'bin/_disk.sh'
    disk.write_text('''hl_disk_preflight() {
  local kb
  kb="$(df -Pk / | awk 'NR==2 {print $4}')"
  [[ "$kb" =~ ^[0-9]+$ ]] && (( kb >= 5 * 1024 * 1024 ))
}
''')
    embedder = ROOT / 'bin/embedder.sh'
    original = embedder.read_text().split('\n', 1)[1]
    embedder.write_text('''#!/usr/bin/env bash
docker() {
  case "${1:-} ${2:-}" in
    'network inspect'|'service inspect'|'node ls') command docker "$@" ;;
    *) echo 'Refusing shared embedder mutation' >&2; return 1 ;;
  esac
}
''' + original)
    original = ROOT / 'bin/secrets.canonical.sh'
    original.write_text((ROOT / 'bin/secrets.sh').read_text())
    (ROOT / 'bin/secrets.sh').write_text('''#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
 shared|shared-live) docker secret inspect deepseek_api_key >/dev/null; exit 0 ;;
 org) [[ "${2:-}" == ola42test ]] || exit 2 ;;
 *) exit 2 ;;
esac
source "$(dirname "${BASH_SOURCE[0]}")/secrets.canonical.sh"
''')


def load_state(env):
    owner = json.loads((STATE / 'owner.json').read_text())
    if owner['core_image'] != CORE_IMAGE or owner['build'] != BUILD:
        raise RuntimeError('Prepared ownership belongs to another candidate')
    orgdir = ROOT / 'orgs' / ORG
    orgdir.mkdir(exist_ok=True)
    shutil.copyfile(STATE / 'core.enc', orgdir / 'secrets.enc')
    shutil.copyfile(STATE / 'config.toml', orgdir / 'config.toml')
    return owner, helpers.decrypt(STATE / 'core.enc', env), helpers.decrypt(STATE / 'edge.enc', env)


def edge_cli(cfg, owner, args):
    # Run CLI in the one current edge container on its pinned worker; no plaintext args.
    script = '''set -eu
ids=$(docker ps -q --filter label=com.docker.swarm.service.name=ola42edge_edge)
test -n "$ids"; test "$(printf '%s\n' "$ids" | wc -l)" -eq 1
docker exec "$ids" python /edge/entry.py ''' + ' '.join(args)
    return command(['ssh', '-i', str(cfg.node_ssh_key_path), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
        '-o', 'StrictHostKeyChecking=accept-new', '-o', 'UserKnownHostsFile=' + str(cfg.node_known_hosts_path),
        f'{cfg.node_ssh_user}@{owner["address"]}', script])


def guard_edge(cfg, owner, *, edge_image=EDGE_IMAGE):
    for kind in ('service', 'network', 'config'):
        names = command(['docker', kind, 'ls', '--format', '{{.Name}}']).splitlines()
        scoped = [n for n in names if n.startswith(STACK + '_')]
        if not (STATE / 'edge-started').exists() and scoped:
            raise RuntimeError('Edge namespace occupied before first deployment')
        if kind == 'service':
            for service in inspect(kind, scoped):
                if service['Spec'].get('Labels', {}).get('ola42.owner') != owner['operation_id']:
                    raise RuntimeError('Refusing to adopt another edge service')
                expected = {STACK + '_edge': edge_image, STACK + '_route-db': PG_IMAGE}
                if service['Spec']['TaskTemplate']['ContainerSpec']['Image'] != expected.get(service['Spec']['Name']):
                    raise RuntimeError('Existing edge image is outside this candidate')
    script = "docker volume inspect ola42edge_routes --format '{{json .Labels}}'"
    ssh = ['ssh', '-i', str(cfg.node_ssh_key_path), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
           '-o', 'StrictHostKeyChecking=accept-new', '-o', 'UserKnownHostsFile=' + str(cfg.node_known_hosts_path),
           f'{cfg.node_ssh_user}@{owner["address"]}']
    volumes = command(ssh + ["docker volume ls --format '{{.Name}}'"]).splitlines()
    if STACK + '_routes' in volumes:
        labels = json.loads(command(ssh + [script])) or {}
        if not (STATE / 'edge-started').exists() or labels.get('ola42.owner') != owner['operation_id']:
            raise RuntimeError('Refusing to adopt another route database volume')
    (STATE / 'edge-started').touch(mode=0o600, exist_ok=True)


def secret_create(name, value):
    existing = command(['docker', 'secret', 'ls', '--format', '{{.Name}}']).splitlines()
    fingerprint = hashlib.sha256(value.encode()).hexdigest()
    if name in existing:
        current = inspect('secret', [name])[0]['Spec'].get('Labels', {})
        if current.get('ola42.fingerprint') != fingerprint:
            raise RuntimeError('Refusing replacement of an unowned edge secret')
        return
    command(['docker', 'secret', 'create', '--label', 'ola42.fingerprint=' + fingerprint, name, '-'], input=value)


def public_json(host, path):
    request = urllib.request.Request('https://' + host + '.stevin.app/' + path,
                                     headers={'User-Agent': 'curl/8.0'})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f'Public probe {host}/{path} returned HTTP {error.code}') from None


def verify_core(cfg, core, env):
    role = command(['psql', '-h', cfg.pg_host, '-p', cfg.pg_port, '-U', ORG, '-d', 'hl_' + ORG,
                    '-At', '-c', "SELECT role FROM person WHERE email='z.yin9898@gmail.com';"],
                   env={**env, 'PGPASSWORD': core['pg_password']}).strip()
    if role != 'owner':
        raise RuntimeError('Bootstrap owner receipt is missing')
    helpers.verify_tasks(ORG + '_core', CORE_IMAGE)
    public_json(ORG, 'readyz')
    if public_json(ORG, 'version').get('build') != BUILD:
        raise RuntimeError('Core hostname does not serve the approved candidate')
    print('Candidate core and owner verified')


def verify(cfg, owner, *, image=CORE_IMAGE, build=BUILD, edge_image=EDGE_IMAGE):
    helpers.verify_tasks(ORG + '_core', image)
    entry_name = next(iter(stack(ROOT, owner['node'], owner['operation_id'])['configs']))
    helpers.verify_tasks(STACK + '_edge', edge_image, config_name=STACK + '_' + entry_name)
    helpers.verify_tasks(STACK + '_route-db', PG_IMAGE)
    verify_public_route(ORG, 'version', 'build', build)
    verify_public_route(ORG, 'readyz', 'status', 'ready')
    verify_public_route(STACK, 'healthz', 'status', 'ok')
    print('Infrastructure ready at exact candidate; real Slack acceptance is still pending')


def verify_public_route(host, path, field, expected):
    # Swarm's desired task can be running before Traefik sees its replacement.
    for attempt in range(10):
        try:
            if public_json(host, path).get(field) == expected:
                return
            detail = 'unexpected response'
        except (RuntimeError, urllib.error.URLError, TimeoutError) as exc:
            detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        if attempt < 9:
            time.sleep(3)
    raise RuntimeError(f'Scoped public route {host}/{path} did not converge ({detail})')


def core_query(cfg, core, env, query):
    return command(['psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-h', cfg.pg_host, '-p', cfg.pg_port,
                    '-U', ORG, '-d', f'hl_{ORG}', '-c', query],
                   env={**env, 'PGPASSWORD': core['pg_password']}).strip()


def owner_binding(cfg, core, env):
    binding = core_query(cfg, core, env, f"""
        SELECT p.id, i.external_id FROM person p JOIN user_identities i ON i.person_id = p.id
        WHERE p.email = 'z.yin9898@gmail.com' AND p.role = 'owner' AND p.status = 'active'
          AND p.login_enabled_at IS NOT NULL AND i.provider = 'slack' AND i.kind = 'user_id'
          AND i.external_id LIKE '{TEAM}:%' ORDER BY p.id, i.external_id;
    """)
    if not binding:
        raise RuntimeError('The approved owner Slack binding is absent')
    return hashlib.sha256(binding.encode()).hexdigest()


def core_container():
    return inspect('service', [ORG + '_core'])[0]['Spec']['TaskTemplate']['ContainerSpec']


def verify_slack_core_config(container, owner, *, email_link=False):
    env = dict(value.split('=', 1) for value in container['Env'])
    expected = {'HL_TENANT_ID': ORG, 'HL_PG_DBNAME': f'hl_{ORG}', 'HL_SLACK_BOT_ENABLED': 'true',
                'HL_SLACK_TEAM_ID': TEAM, 'HL_SLACK_API_APP_ID': APP, 'HL_SLACK_BOT_USER_ID': owner['bot_user_id'],
                'HL_MAIL_BACKEND': 'smtp'}
    if email_link:
        expected['HL_SLACK_EMAIL_LINK_ENABLED'] = 'true'
    if any(env.get(key) != value for key, value in expected.items()):
        raise RuntimeError('The existing core is outside the approved Slack and SMTP configuration')
    files = {item['File']['Name'] for item in container.get('Secrets', [])}
    required = {'smtp_username', 'smtp_password', 'slack_client_id', 'slack_client_secret', 'slack_bot_token', 'slack_edge_key'}
    if not required <= files:
        raise RuntimeError('Required Slack and SMTP secret mounts are missing')


def upgrade_core(cfg, env, owner, core, edge, image, build):
    candidate = CORE_UPGRADES.get((image, build))
    if candidate is None:
        raise RuntimeError('Only a pinned Slack CI candidate is permitted')
    previous_image, previous_build, previous_revision, target_revision = candidate
    live = core_container()
    current = live['Image']
    if current not in {previous_image, image}:
        raise RuntimeError('Refusing to update an unrecognized ola42test image')
    verify_slack_core_config(live, owner, email_link=current != CORE_IMAGE)
    binding = owner_binding(cfg, core, env)
    revision_query = 'SELECT version_num FROM alembic_version;'
    revision = core_query(cfg, core, env, revision_query)
    marker = STATE / f'email-rollout-{build}.json'
    expected = {'previous_image': previous_image, 'image': image, 'build': build, 'owner_binding': binding}
    if marker.exists():
        if json.loads(marker.read_text()) != expected:
            raise RuntimeError('Rollout candidate or owner binding differs from its recorded preflight')
    elif current == image:
        raise RuntimeError('Candidate is already running without the recorded preflight')
    if revision != previous_revision and not (revision == target_revision and marker.exists()):
        raise RuntimeError('Unexpected ola42test schema revision')
    if current == image and revision != target_revision:
        raise RuntimeError('Running candidate does not have its expected ola42test schema')

    if current == previous_image:
        # On a recorded retry the additive migration may have landed before the core roll.
        verify(cfg, owner, image=previous_image, build=previous_build)
        preflight(cfg, owner['node'])
        if slack_identity(core['slack_bot_token']) != owner['bot_user_id']:
            raise RuntimeError('Bot identity changed')
        command(['docker', 'pull', image])
        actual = command(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python', image,
                          '-c', "import os; print(os.environ['HL_BUILD_SHA'])"]).strip()
        if actual != build:
            raise RuntimeError('Candidate build does not match the approved CI build')

        config_file = ROOT / 'orgs' / ORG / 'config.toml'
        config = config_file.read_text()
        if 'HL_SLACK_EMAIL_LINK_ENABLED' in tomllib.loads(config)['env']:
            raise RuntimeError('Original isolated configuration already declares a Slack email flag')
        config_file.write_text(config.replace('[env]\n', '[env]\nHL_SLACK_EMAIL_LINK_ENABLED = "true"\n', 1))
        scoped_helpers()
        # The provision path can materialize secrets. This rollout requires the original mounts.
        (ROOT / 'bin/secrets.sh').write_text('''#!/usr/bin/env bash
set -euo pipefail
[[ "$*" == "org ola42test" || "$*" == "shared-live" ]]
''')
        (ROOT / 'bin/_blob.sh').write_text('''hl_blob_ensure() {
  [[ "$1" == ola42test ]] && docker secret inspect ola42test_blob_access_key ola42test_blob_secret_key >/dev/null
}
''')
        if not marker.exists():
            with os.fdopen(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
                json.dump(expected, output)
        print('Original core, Bot identity, SMTP and owner binding verified', flush=True)
        # deploy.sh backs up before applying the additive revision and waits for the new task.
        deploy_env = {**env, 'BACKUP_DIR': str(STATE.parent / 'backups')}
        result = command(['bash', str(ROOT / 'bin/deploy.sh'), ORG, image], env=deploy_env)
        for line in result.splitlines():
            if line.startswith((f'backed up {ORG}: ', f'migrating {ORG}', 'healthy')):
                print(line, flush=True)

    verify(cfg, owner, image=image, build=build)
    verify_slack_core_config(core_container(), owner, email_link=True)
    if core_query(cfg, core, env, revision_query) != target_revision:
        raise RuntimeError('Pinned Slack migration was not applied to ola42test')
    if owner_binding(cfg, core, env) != binding:
        raise RuntimeError('The approved owner Slack binding changed during rollout')
    signed_probe(edge['signing_secret'])
    print(json.dumps({'org': ORG, 'build': build, 'image': image, 'schema': target_revision,
                      'owner_slack_binding_preserved': True,
                      'slack_email_link_enabled': True, 'slack_bot_enabled': True}), flush=True)


def member_lookup(cfg, env, owner, core, token):
    email = core_query(cfg, core, env, f"""
        SELECT lower(email) FROM person WHERE id = '{SLACK_TEST_MEMBER_ID}'
        AND role = 'member' AND status = 'active' AND login_enabled_at IS NOT NULL;
    """)
    if not email or '\n' in email:
        raise RuntimeError('The approved test member is absent')
    if slack_identity(token) != owner['bot_user_id']:
        raise RuntimeError('Bot identity changed')

    def check(method, params):
        # Return only an allowlisted Slack error or a comparison to the exact fixture.
        body = slack_api(token, method, params)
        if body.get('ok') is not True:
            error = body.get('error')
            return {'error': error if error in {'missing_scope', 'users_not_found', 'invalid_auth',
                                                'not_allowed_token_type', 'access_denied', 'ratelimited'} else 'other'}
        user = body.get('user') or {}
        profile = user.get('profile') or {}
        return {'expected_user': user.get('id') == SLACK_TEST_USER_ID, 'expected_team': user.get('team_id') == TEAM,
                'expected_email': str(profile.get('email', '')).strip().lower() == email,
                'is_restricted': user.get('is_restricted') if type(user.get('is_restricted')) is bool else None,
                'is_ultra_restricted': user.get('is_ultra_restricted') if type(user.get('is_ultra_restricted')) is bool else None}

    return {'lookup_by_email': check('users.lookupByEmail', {'email': email}),
            'users_info': check('users.info', {'user': SLACK_TEST_USER_ID})}


def verify_admin_core(cfg, env, owner, core):
    verify(cfg, owner, image=SLACK_ADMIN_IMAGE, build=SLACK_ADMIN_BUILD)
    verify_slack_core_config(core_container(), owner, email_link=True)
    if core_query(cfg, core, env, 'SELECT version_num FROM alembic_version;') != SLACK_ADMIN_REVISION:
        raise RuntimeError('Unexpected ola42test schema revision')


def check_admin_sign_in(cfg, env, owner, core, edge):
    verify_admin_core(cfg, env, owner, core)
    print(json.dumps(member_lookup(cfg, env, owner, core, core['slack_bot_token'])), flush=True)
    signed_probe(edge['signing_secret'])


def enable_card_route(cfg, owner, signing_secret, *, edge_image=EDGE_IMAGE):
    """Update only the dedicated router's service label and verify its callback path."""
    guard_edge(cfg, owner, edge_image=edge_image)
    service = STACK + '_edge'
    current = inspect('service', [service])[0]['Spec']['Labels'].get(ROUTER_LABEL)
    if current not in {PREVIOUS_RULE, INTERACTION_RULE}:
        raise RuntimeError('Unexpected dedicated Slack router rule')
    if current == PREVIOUS_RULE:
        set_card_route(INTERACTION_RULE)
    try:
        verify_interaction_route(cfg, owner, signing_secret)
    except Exception:
        if current == PREVIOUS_RULE:
            set_card_route(PREVIOUS_RULE)
        raise
    return current == PREVIOUS_RULE


def set_card_route(rule):
    command(['docker', 'service', 'update', '--detach=false', '--label-add',
             f'{ROUTER_LABEL}={rule}', STACK + '_edge'])


def test_route_status(cfg, owner):
    code = """import asyncio, os, runpy
from hl_edge.routing import PostgresRouteStore
os.environ.update(runpy.run_path('/edge/entry.py')['environment']())
async def check():
    store = PostgresRouteStore(os.environ['HLEDGE_DATABASE_URL'])
    await store.pool.open()
    try:
        route = await store.get('T0CEVA9UKS4')
        if route is None:
            print('missing')
        elif (route.instance_base_url != 'https://ola42test.stevin.app'
              or route.hmac_key_ref != 'HLEDGE_KEY_OLA42TEST' or not route.key()):
            print('unexpected')
        else:
            print(route.status)
    finally:
        await store.close()
asyncio.run(check())
"""
    script = '''set -eu
ids=$(docker ps -q --filter label=com.docker.swarm.service.name=ola42edge_edge)
test -n "$ids"; test "$(printf '%s\n' "$ids" | wc -l)" -eq 1
docker exec "$ids" python -c ''' + shlex.quote(code)
    status = command(['ssh', '-i', str(cfg.node_ssh_key_path), '-o', 'BatchMode=yes',
                      '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=accept-new',
                      '-o', 'UserKnownHostsFile=' + str(cfg.node_known_hosts_path),
                      f'{cfg.node_ssh_user}@{owner["address"]}', script]).strip()
    if status not in {'active', 'revoked'}:
        reason = status if status in {'missing', 'unexpected'} else 'unknown'
        raise RuntimeError(f'Dedicated Slack workspace route is {reason}')
    return status


def upgrade_cards(cfg, env, owner, core, edge):
    """Pin the isolated core and edge to the reviewed card candidates."""
    live = core_container()
    current = live['Image']
    edge_service = STACK + '_edge'
    current_edge = inspect('service', [edge_service])[0]['Spec']['TaskTemplate']['ContainerSpec']['Image']
    if current_edge not in {EDGE_IMAGE, SLACK_CARDS_EDGE_IMAGE}:
        raise RuntimeError('Refusing to update an unrecognized dedicated Slack edge image')
    known_builds = {
        SLACK_PREVIOUS_CARDS_IMAGE: SLACK_PREVIOUS_CARDS_BUILD,
        SLACK_CARDS_IMAGE: SLACK_CARDS_BUILD,
    }
    if current not in known_builds:
        raise RuntimeError('Refusing to update an unrecognized ola42test image')
    verify_slack_core_config(live, owner, email_link=True)
    revision_query = 'SELECT version_num FROM alembic_version;'
    if core_query(cfg, core, env, revision_query) != SLACK_ADMIN_REVISION:
        raise RuntimeError('Unexpected ola42test schema revision')
    fixture_ids = ', '.join(f"'{value}'" for value in CARD_TEST_IDS)
    if core_query(cfg, core, env, f'SELECT count(*) FROM automations WHERE id IN ({fixture_ids});') != '0':
        raise RuntimeError('A proposed card fixture unexpectedly matches a live automation')
    binding = owner_binding(cfg, core, env)
    if slack_identity(core['slack_bot_token']) != owner['bot_user_id']:
        raise RuntimeError('Bot identity changed')
    verify(cfg, owner, image=current, build=known_builds[current], edge_image=current_edge)
    guard_edge(cfg, owner, edge_image=current_edge)
    route_status = test_route_status(cfg, owner)
    preflight(cfg, owner['node'])
    service = ORG + '_core'
    if current != SLACK_CARDS_IMAGE:
        command(['docker', 'pull', SLACK_CARDS_IMAGE])
        actual = command(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python',
                          SLACK_CARDS_IMAGE, '-c', "import os; print(os.environ['HL_BUILD_SHA'])"]).strip()
        if actual != SLACK_CARDS_BUILD:
            raise RuntimeError('Candidate image does not match its CI build')
    if current_edge != SLACK_CARDS_EDGE_IMAGE:
        command(['docker', 'pull', SLACK_CARDS_EDGE_IMAGE])
    route_changed = False
    route_reactivated = False
    edge_update_started = False
    try:
        # The current app token and exact pre-existing destination were
        # validated above. Restore only this workspace's dedicated route.
        if route_status == 'revoked':
            if edge_cli(cfg, owner, ['set-status', '--team-id', TEAM, '--status', 'active']).strip() != 'updated':
                raise RuntimeError('Dedicated workspace route could not be reactivated')
            route_reactivated = True
            if test_route_status(cfg, owner) != 'active':
                raise RuntimeError('Dedicated workspace route did not become active')
            print('Reactivated the verified workspace route to ola42test', flush=True)
        if current_edge != SLACK_CARDS_EDGE_IMAGE:
            edge_update_started = True
            command(['docker', 'service', 'update', '--detach=false', '--with-registry-auth',
                     '--image', SLACK_CARDS_EDGE_IMAGE, edge_service])
            verify(cfg, owner, image=current, build=known_builds[current], edge_image=SLACK_CARDS_EDGE_IMAGE)
        # The existing core validates the same envelope. Verify it on the
        # dedicated edge before switching the core's identity budget.
        route_changed = enable_card_route(cfg, owner, edge['signing_secret'],
                                          edge_image=SLACK_CARDS_EDGE_IMAGE)
        if current != SLACK_CARDS_IMAGE:
            print('Updating the isolated core image', flush=True)
            command(['docker', 'service', 'update', '--detach=false', '--with-registry-auth',
                     '--image', SLACK_CARDS_IMAGE, service])
        verify(cfg, owner, image=SLACK_CARDS_IMAGE, build=SLACK_CARDS_BUILD, edge_image=SLACK_CARDS_EDGE_IMAGE)
        verify_slack_core_config(core_container(), owner, email_link=True)
        if (owner_binding(cfg, core, env) != binding
                or core_query(cfg, core, env, revision_query) != SLACK_ADMIN_REVISION):
            raise RuntimeError('The test database changed during the card rollout')
        print('Verifying signed callback after both image updates', flush=True)
        verify_interaction_route(cfg, owner, edge['signing_secret'])
    except Exception:
        if route_changed:
            set_card_route(PREVIOUS_RULE)
        if route_reactivated:
            edge_cli(cfg, owner, ['set-status', '--team-id', TEAM, '--status', 'revoked'])
        rolled_back_core = current != SLACK_CARDS_IMAGE and core_container()['Image'] == SLACK_CARDS_IMAGE
        if rolled_back_core:
            command(['docker', 'service', 'update', '--detach=false', '--with-registry-auth',
                     '--image', current, service])
        if edge_update_started:
            command(['docker', 'service', 'update', '--detach=false', '--with-registry-auth',
                     '--image', current_edge, edge_service])
        if rolled_back_core or edge_update_started:
            verify(cfg, owner, image=current, build=known_builds[current], edge_image=current_edge)
            print('Restored the previous ola42test images after verification failed', flush=True)
        raise
    second_account_linked = core_query(cfg, core, env, f"""
        SELECT EXISTS (SELECT 1 FROM person p JOIN user_identities i ON i.person_id = p.id
        WHERE p.id = '{SLACK_TEST_MEMBER_ID}' AND p.status = 'active'
        AND p.login_enabled_at IS NOT NULL AND NOT p.must_change_password
        AND i.provider = 'slack' AND i.kind = 'user_id'
        AND i.external_id = '{TEAM}:{SLACK_TEST_USER_ID}');
    """) == 't'
    print(json.dumps({'org': ORG, 'image': SLACK_CARDS_IMAGE, 'build': SLACK_CARDS_BUILD,
                      'edge_image': SLACK_CARDS_EDGE_IMAGE,
                      'schema': SLACK_ADMIN_REVISION, 'interaction_route': 'verified',
                      'second_account_linked': second_account_linked,
                      'verified_absent_automation_ids': CARD_TEST_IDS}), flush=True)


def verify_recap_grant(token, owner):
    if slack_identity(token) != owner['bot_user_id']:
        raise RuntimeError('Bot identity changed')
    request = urllib.request.Request('https://slack.com/api/auth.test', data=b'',
                                     headers={'Authorization': 'Bearer ' + token})
    with urllib.request.urlopen(request, timeout=15) as response:
        scopes = {scope.strip() for scope in response.headers.get('x-oauth-scopes', '').split(',')}
    if 'channels:history' not in scopes or 'groups:history' in scopes:
        raise RuntimeError('The installed test Bot token lacks the approved public-only history grant')


def upgrade_recap(cfg, env, owner, core, edge):
    """Roll out the pinned recap and enable it in the four Stevinhq public channels."""
    def history_env(container):
        return [value for value in container['Env'] if value.startswith(SLACK_RECAP_ENV)]

    live = core_container()
    known = {
        SLACK_CARDS_IMAGE: SLACK_CARDS_BUILD,
        SLACK_PREVIOUS_RECAP_IMAGE: SLACK_PREVIOUS_RECAP_BUILD,
        SLACK_RECAP_IMAGE: SLACK_RECAP_BUILD,
    }
    current = live['Image']
    if current not in known:
        raise RuntimeError('Refusing to update an unrecognized ola42test image')
    recap_vars = history_env(live)
    allowed_history_vars = ([],) if current == SLACK_CARDS_IMAGE else (
        [SLACK_RECAP_CANARY], [SLACK_RECAP_CHANNELS],
    )
    if recap_vars not in allowed_history_vars:
        raise RuntimeError('Unexpected existing ola42test history allowlist')
    verify_slack_core_config(live, owner, email_link=True)
    revision_query = 'SELECT version_num FROM alembic_version;'
    if core_query(cfg, core, env, revision_query) != SLACK_ADMIN_REVISION:
        raise RuntimeError('Unexpected ola42test schema revision')
    binding = owner_binding(cfg, core, env)
    verify_recap_grant(core['slack_bot_token'], owner)
    print('The existing test Bot token has the approved public-channel history scope', flush=True)
    verify(cfg, owner, image=current, build=known[current], edge_image=SLACK_CARDS_EDGE_IMAGE)
    guard_edge(cfg, owner, edge_image=SLACK_CARDS_EDGE_IMAGE)
    if test_route_status(cfg, owner) != 'active':
        raise RuntimeError('The dedicated Slack route is inactive')
    def read_edge_logs(started):
        return command(edge_log_command(cfg, owner, started), timeout=15)

    print('Checking the signed Slack events route before core update', flush=True)
    signed_probe(edge['signing_secret'], read_logs=read_edge_logs)
    preflight(cfg, owner['node'])
    service = ORG + '_core'
    update_started = False
    try:
        image_args = []
        if current != SLACK_RECAP_IMAGE:
            command(['docker', 'pull', SLACK_RECAP_IMAGE])
            actual = command(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python',
                              SLACK_RECAP_IMAGE, '-c', "import os; print(os.environ['HL_BUILD_SHA'])"]).strip()
            if actual != SLACK_RECAP_BUILD:
                raise RuntimeError('Candidate image does not match its Linux CI build')
            image_args = ['--with-registry-auth', '--image', SLACK_RECAP_IMAGE]
        if image_args or recap_vars != [SLACK_RECAP_CHANNELS]:
            update_started = True
            command(['docker', 'service', 'update', '--detach=false', *image_args,
                     '--env-add', SLACK_RECAP_CHANNELS, service])
        verify(cfg, owner, image=SLACK_RECAP_IMAGE, build=SLACK_RECAP_BUILD,
               edge_image=SLACK_CARDS_EDGE_IMAGE)
        candidate = core_container()
        verify_slack_core_config(candidate, owner, email_link=True)
        if history_env(candidate) != [SLACK_RECAP_CHANNELS]:
            raise RuntimeError('The recap allowlist did not converge')
        if (owner_binding(cfg, core, env) != binding
                or core_query(cfg, core, env, revision_query) != SLACK_ADMIN_REVISION):
            raise RuntimeError('The test database changed during the recap rollout')
        signed_probe(edge['signing_secret'], read_logs=read_edge_logs)
    except Exception:
        if update_started:
            failed = core_container()
            if failed['Image'] == SLACK_RECAP_IMAGE and history_env(failed) == [SLACK_RECAP_CHANNELS]:
                command(['docker', 'service', 'rollback', '--detach=false', service])
                verify(cfg, owner, image=current, build=known[current], edge_image=SLACK_CARDS_EDGE_IMAGE)
                if history_env(core_container()) != recap_vars:
                    raise RuntimeError('The previous ola42test history allowlist was not restored')
                print('Restored the previous ola42test core after verification failed', flush=True)
        raise
    print(json.dumps({'org': ORG, 'image': SLACK_RECAP_IMAGE, 'build': SLACK_RECAP_BUILD,
                      'history_channels': SLACK_RECAP_CHANNEL_IDS, 'schema': SLACK_ADMIN_REVISION}), flush=True)


def edge_log_command(cfg, owner, started, *, edge_stack=STACK):
    # Read from the one running container on its owner-pinned worker. The
    # Swarm manager can return partial streams or reject service log reads.
    script = f'''set -eu
ids=$(docker ps -q --filter label=com.docker.swarm.service.name={edge_stack}_edge)
test -n "$ids"; test "$(printf '%s\\n' "$ids" | wc -l)" -eq 1
docker logs --since ''' + shlex.quote(started) + ' "$ids" 2>&1'
    return ['ssh', '-i', str(cfg.node_ssh_key_path), '-o', 'BatchMode=yes',
            '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=accept-new',
            '-o', 'UserKnownHostsFile=' + str(cfg.node_known_hosts_path),
            f'{cfg.node_ssh_user}@{owner["address"]}', script]


def verify_interaction_route(cfg, owner, signing_secret):
    url = 'https://ola42edge.stevin.app/slack/interactions'
    # The interaction has the normal envelope identifiers. Its invalid event
    # must fail core validation before admission, so it cannot start a turn.
    raw = urllib.parse.urlencode({'payload': json.dumps({
        'type': 'block_actions', 'team': {'id': TEAM}, 'api_app_id': APP, 'event': [],
        'actions': [{'action_ts': f'{time.time():.6f}'}],
    })}).encode()

    def post(signed):
        headers = {'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': 'curl/8.0'}
        if signed:
            stamp = str(int(time.time()))
            headers.update({'X-Slack-Request-Timestamp': stamp, 'X-Slack-Signature': 'v0=' +
                            hmac.new(signing_secret.encode(), b'v0:' + stamp.encode() + b':' + raw,
                                     hashlib.sha256).hexdigest()})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=raw, headers=headers),
                                        timeout=10) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    for _ in range(12):
        if post(False) == 401:
            break
        time.sleep(2)
    else:
        raise RuntimeError('Dedicated Slack interaction endpoint did not reject an unsigned request')
    started = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    worker = edge_log_command(cfg, owner, started)
    for _ in range(6):
        status = post(True)
        try:
            logs = command(worker, timeout=15)
        except (RuntimeError, subprocess.TimeoutExpired):
            # Keep signed proof mandatory even if the worker log read needs retry.
            logs = ''
        if status == 200 and f'forward team={TEAM} refused by instance: 422' in logs:
            print('Verified the dedicated interaction path and signed forwarding without admitting a turn',
                  flush=True)
            return
        if status != 200:
            frames = re.findall(r'hl_edge/([a-z_]+\.py)", line (\d+), in ([a-z_]+)', logs)
            types = re.findall(r'\b([A-Z][A-Za-z]*(?:Error|Exception)):', logs)
            if frames or types:
                print('Edge diagnostic: ' + ', '.join(':'.join(frame) for frame in frames[-6:])
                      + ' ' + ', '.join(types[-6:]), flush=True)
        time.sleep(2)
    raise RuntimeError(f'Missing signed interaction Edge-to-Core receipt (edge HTTP {status})')


def token_rejected(auth):
    return auth.get('ok') is False and auth.get('error') in {'token_revoked', 'invalid_auth', 'account_inactive'}


def revoke_previous_bot_token(owner, core):
    # This receipt fences out a rerun after core.enc contains a valid replacement.
    receipt = STATE / 'previous-bot-token-revoked'
    if receipt.exists():
        print('Previous test Bot token revocation already recorded', flush=True)
        return
    token = core['slack_bot_token']
    if not token_rejected(slack_api(token, 'auth.test', {})):
        if slack_identity(token) != owner['bot_user_id']:
            raise RuntimeError('Refusing to revoke an unrecognized Bot token')
        revoked = slack_api(token, 'auth.revoke', {})
        if revoked.get('revoked') is not True or not token_rejected(slack_api(token, 'auth.test', {})):
            raise RuntimeError('Slack has not confirmed the previous Bot token is invalid')
    receipt.touch(mode=0o600, exist_ok=False)
    print('Slack rejects the previous test Bot token', flush=True)


def replace_bot_token(cfg, env, owner, core, edge):
    credential_file = ROOT / 'slack-credentials.enc'
    try:
        verify_admin_core(cfg, env, owner, core)
        supplied = helpers.decrypt(credential_file, env)
    finally:
        credential_file.unlink(missing_ok=True)
    token = supplied.get('bot_token', '')
    if set(supplied) != {'bot_token'} or not re.fullmatch(r'xoxb-[a-zA-Z0-9-]+', token):
        raise RuntimeError('Expected exactly one encrypted replacement Bot token')
    current = core['slack_bot_token']
    if current != token:
        if not token_rejected(slack_api(current, 'auth.test', {})):
            raise RuntimeError('The previous Bot token has not been revoked')
        (STATE / 'previous-bot-token-revoked').touch(mode=0o600, exist_ok=True)
    lookup = member_lookup(cfg, env, owner, core, token)['lookup_by_email']
    if any(lookup.get(key) is not True for key in ('expected_user', 'expected_team', 'expected_email')) or any(
        lookup.get(key) is not False for key in ('is_restricted', 'is_ultra_restricted')
    ):
        raise RuntimeError('The replacement Bot token cannot resolve the approved member')

    # Swarm secrets are immutable. Mount a temporary replacement while recreating
    # the canonical name so the next regular stack deploy sees the new value as well.
    canonical = ORG + '_slack_bot_token'
    staging = canonical + '_replacement'
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    service = ORG + '_core'

    def mount():
        matches = [secret for secret in core_container().get('Secrets', [])
                   if secret['File']['Name'] == 'slack_bot_token']
        if len(matches) != 1 or matches[0]['SecretName'] not in {canonical, staging}:
            raise RuntimeError('Unexpected test core Bot secret mount')
        return matches[0]

    def switch_to(name):
        previous = mount()
        if previous['SecretName'] == name:
            return
        file = previous['File']
        target = f"source={name},target=slack_bot_token,uid={file['UID']},gid={file['GID']},mode={file['Mode']:04o}"
        command(['docker', 'service', 'update', '--detach=false', '--secret-rm', previous['SecretName'],
                 '--secret-add', target, service])
        helpers.verify_tasks(service, SLACK_ADMIN_IMAGE)
        if mount()['SecretName'] != name:
            raise RuntimeError('Test core did not converge to the replacement secret')

    secret_names = command(['docker', 'secret', 'ls', '--format', '{{.Name}}']).splitlines()
    labels = inspect('secret', [canonical])[0]['Spec'].get('Labels', {}) if canonical in secret_names else {}
    if labels.get('ola42.fingerprint') != fingerprint:
        secret_create(staging, token)
        switch_to(staging)
        if canonical in secret_names:
            command(['docker', 'secret', 'rm', canonical])
        secret_create(canonical, token)
    switch_to(canonical)
    verify_admin_core(cfg, env, owner, core)
    if current != token:
        with tempfile.TemporaryDirectory(prefix='bot-token-', dir=STATE) as tmp:
            encrypted = Path(tmp) / 'core.enc'
            encrypt({**core, 'slack_bot_token': token}, encrypted, env)
            encrypted.replace(STATE / 'core.enc')
    if staging in command(['docker', 'secret', 'ls', '--format', '{{.Name}}']).splitlines():
        command(['docker', 'secret', 'rm', staging])
    print('Previous Bot token revoked; replacement verified against the same Slack app and test member', flush=True)
    signed_probe(edge['signing_secret'])


def signed_probe(signing_secret, *, read_logs=None, edge_stack=STACK, app_id=APP):
    def post(payload, signed=True):
        raw = json.dumps(payload, separators=(',', ':')).encode()
        stamp = str(int(time.time()))
        headers = {'Content-Type': 'application/json', 'User-Agent': 'curl/8.0'}
        if signed:
            headers.update({'X-Slack-Request-Timestamp': stamp, 'X-Slack-Signature': 'v0=' +
                hmac.new(signing_secret.encode(), b'v0:' + stamp.encode() + b':' + raw, hashlib.sha256).hexdigest()})
        request = urllib.request.Request(f'https://{edge_stack}.stevin.app/slack/events', data=raw, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, b''
    challenge = 'ola42-' + secrets.token_hex(8)
    payload = {'type': 'url_verification', 'challenge': challenge}
    if post(payload, signed=False)[0] != 401:
        raise RuntimeError('Unsigned Slack payload was not rejected')
    code, raw = post(payload)
    if code != 200 or json.loads(raw).get('challenge') != challenge:
        raise RuntimeError('Signed Slack challenge failed')
    started = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    # Empty delivery_id passes edge signing/routing but fails the core schema at 422.
    # This deliberately cannot admit a turn or contact Slack users.
    route_status = post({'type': 'event_callback', 'team_id': TEAM, 'api_app_id': app_id, 'event': {}})[0]
    logs = (read_logs(started) if read_logs is not None else
            command(['docker', 'service', 'logs', '--since', started, edge_stack + '_edge'], merge_output=True))
    if route_status != 200:
        # Only forward status codes are logged; upstream response bodies may contain org data.
        statuses = re.findall(rf'forward team={TEAM} refused by instance: ([1-5][0-9]{{2}})', logs)
        upstream = ','.join(sorted(set(statuses))) or 'no upstream status'
        raise RuntimeError(f'Signed route probe failed: edge HTTP {route_status}; {upstream}')
    if f'forward team={TEAM} refused by instance: 422' not in logs:
        raise RuntimeError('Missing authenticated edge-to-core rejection receipt')
    print('Verified unsigned rejection, signed challenge, and authenticated edge-to-core schema rejection; no user turn admitted')


def behavior_probe(cfg, owner, mode):
    """Execute only the reviewed candidate's separate probe process, never hl run."""
    if mode not in {'dedupe-replay', 'outbox-probe', 'approval-prepare', 'approval-audit'}:
        raise RuntimeError('Unknown behavior probe mode')
    context = {'org': ORG, 'build': BUILD, 'team': TEAM, 'app': APP, 'bot': owner['bot_user_id']}
    checkpoint = STATE / 'approval-checkpoint.json'
    if mode == 'approval-prepare':
        context.update(approval_marker='OLA42-APPROVAL-CANCEL-' + secrets.token_hex(12),
                       approval_since=datetime.now(timezone.utc).isoformat())
    elif mode == 'approval-audit':
        if not checkpoint.is_file():
            raise RuntimeError('Run approval-prepare before observing a new approval test')
        saved = json.loads(checkpoint.read_text())
        if not isinstance(saved, dict) or set(saved) != {'approval_marker', 'approval_since'}:
            raise RuntimeError('Approval checkpoint has unexpected fields')
        context.update(saved)
    expected = json.dumps(context, separators=(',', ':'))
    script = '''set -eu
ids=$(docker ps -q --filter label=com.docker.swarm.service.name=ola42test_core)
test -n "$ids"; test "$(printf '%s\\n' "$ids" | wc -l)" -eq 1
test "$(docker inspect --format '{{.Config.Image}}' "$ids")" = ''' + shlex.quote(CORE_IMAGE) + '''
docker exec -i "$ids" /usr/local/bin/hl-entry.sh python - ''' + shlex.quote(mode) + ' ' + shlex.quote(expected)
    result = subprocess.run(['ssh', '-i', str(cfg.node_ssh_key_path), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
        '-o', 'StrictHostKeyChecking=accept-new', '-o', 'UserKnownHostsFile=' + str(cfg.node_known_hosts_path),
        f'{cfg.node_ssh_user}@{owner["address"]}', script],
        input=(ROOT / 'services/slack-acceptance/behavior.py').read_text(), timeout=180,
        capture_output=True, text=True, check=False)
    # Only a structured probe receipt may reach logs. Raw SSH/application stderr
    # can contain provider response bodies; preserve the nonzero result separately.
    try:
        receipt = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError('Behavior probe returned no structured receipt') from None
    if not isinstance(receipt, dict) or receipt.get('status') not in {'pass', 'ready', 'fail', 'not_run', 'error'}:
        raise RuntimeError('Behavior probe did not complete; inspect before retrying')
    print(json.dumps(receipt), flush=True)
    success = 'ready' if mode == 'approval-prepare' else 'pass'
    if result.returncode or receipt['status'] != success:
        raise RuntimeError('Behavior acceptance is not passed; see structured receipt')
    if mode == 'approval-prepare':
        pending = checkpoint.with_suffix('.tmp')
        pending.write_text(json.dumps({k: context[k] for k in ('approval_marker', 'approval_since')}))
        pending.chmod(0o600)
        pending.replace(checkpoint)


def card_log_receipts(lines):
    markers = {
        'core_slack_identity_timeout': r'Slack (card|message) identity lookup timed out at (profile|account)',
        'edge_route_unavailable': r'Slack route database unavailable',
        'edge_ack_timeout': r'Slack interaction acknowledgment deadline exceeded',
        'core_prepare_failed': r'webhook slack: prepare could not decide \((\w+)\)',
        'core_handling_failed': r'Slack (?:handling|dispatch) failed after admission \((\w+)\)',
        'core_duplicate_selection': r'inbound slack: duplicate event question:[\w:.]+ dropped',
        'core_card_edit_failed': r'Slack question card edit failed \((\w+)\)',
        'core_turn_failed': r'(?:Turn failed|turn failed|Could not check question after turn failure)',
        'edge_database_error': r'(?:psycopg|psycopg_pool)\.(OperationalError|PoolTimeout)',
        'edge_upstream_error': r'forward team=T0CEVA9UKS4 (?:failed: (\w+)|(?:instance error|refused by instance): (\d{3}))',
        'http': r'"POST (?:/slack/interactions|/webhook/slack) HTTP/\d(?:\.\d)?" (\d{3})',
    }
    for line in lines.splitlines():
        stamp = line[:19]
        if not re.fullmatch(r'2026-11-14T(?:15:4[7-9]|15:50|16:1[4-9]|16:2[0-9]|16:3[0-9]):\d\d', stamp):
            continue
        for marker, pattern in markers.items():
            match = re.search(pattern, line)
            if match:
                yield [stamp + 'Z', marker, *[group for group in match.groups() if group]]


def diagnose_cards(cfg, core, env, owner):
    channel_id = 'C0CFAGRGV9U'
    message_ids = {'first_select': '1794671270.656659', 'control_select': '1794673059.309799',
                   'first_prompt': '1794671228.450439', 'control_prompt': '1794672985.723759'}
    keys = {name: f"{'question:' if name.endswith('_select') else ''}slack:{TEAM}:{channel_id}:{ts}"
            for name, ts in message_ids.items()}
    values = ', '.join(f"('{label}', '{key}')" for label, key in keys.items())
    receipts = core_query(cfg, core, env, f"""
        BEGIN READ ONLY;
        SELECT label, coalesce(to_char(received AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'), 'absent')
        FROM (VALUES {values}) AS checks(label, key)
        LEFT JOIN webhook_seen ON source_id = 'slack' AND message_id = key ORDER BY label;
        ROLLBACK;
    """)
    print(json.dumps({'ola42test_admissions': receipts.splitlines()}), flush=True)
    for service, expected_owner in ((ORG + '_core', None), (STACK + '_edge', owner['operation_id'])):
        inspected = inspect('service', [service])[0]['Spec']
        if inspected['Name'] != service or (
                expected_owner and inspected.get('Labels', {}).get('ola42.owner') != expected_owner):
            raise RuntimeError('Unexpected diagnostic service identity')
        logs = command(['docker', 'service', 'logs', '--raw', '--timestamps', '--since',
                        '2026-11-14T15:47:00Z', service], merge_output=True, timeout=45)
        print(json.dumps({'service': service, 'matching_receipts': list(card_log_receipts(logs)),
                          'log_lines_read': len(logs.splitlines())}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['preflight', 'prepare', 'core', 'core-check', 'core-upgrade', 'recap-upgrade', 'account-onboarding-inspect', 'account-onboarding-upgrade', 'admin-sign-in-check', 'bot-token-revoke', 'bot-token-replace', 'edge', 'route', 'verify', 'pause',
                                         'dedupe-replay', 'outbox-probe', 'approval-prepare', 'approval-audit', 'card-diagnose', 'marketplace-check', 'marketplace-switch'])
    parser.add_argument('image', nargs='?')
    parser.add_argument('build', nargs='?')
    parser.add_argument('webui', nargs='?')
    args = parser.parse_args()
    cards = (args.mode == 'core-upgrade'
             and (args.image, args.build) == (SLACK_CARDS_IMAGE, SLACK_CARDS_BUILD))
    if args.mode == 'core-upgrade' and not cards and (args.image, args.build) not in CORE_UPGRADES:
        raise RuntimeError('Only a pinned Slack CI candidate is permitted')
    if args.mode == 'recap-upgrade' and (
        not SLACK_RECAP_IMAGE or (args.image, args.build) != (SLACK_RECAP_IMAGE, SLACK_RECAP_BUILD)
    ):
        raise RuntimeError('Only the pinned recap CI candidate is permitted')
    sys.path.insert(0, str(ROOT))
    from bot import config
    cfg = dataclasses.replace(config.load(), repo_dir=ROOT)
    if cfg.dry_run:
        raise RuntimeError('Refusing dry-run credentials on live operator')
    env = {**os.environ, 'SOPS_AGE_KEY': cfg.age_key, 'PG_ADMIN_URL': cfg.pg_admin_url,
           'PG_HOST': cfg.pg_host, 'PG_PORT': cfg.pg_port, **cfg.contabo_env}
    # Fail closed if the shared operator mutex is unavailable. Inherited by scripts.
    with tempfile.TemporaryDirectory(prefix='registry-', dir=ROOT) as docker_config, open('/opt/hl-fleet/.fleet-op.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        env['HL_FLEET_LOCK_HELD'] = '1'
        if args.mode == 'preflight':
            if not STATE.exists():
                namespace_free(cfg)
            print(json.dumps(preflight(cfg)))
            return
        if args.mode == 'prepare':
            prepare(cfg, env)
            return
        owner, core, edge = load_state(env)
        os.environ['DOCKER_CONFIG'] = docker_config
        env['DOCKER_CONFIG'] = docker_config
        if args.mode in {'core', 'core-upgrade', 'recap-upgrade', 'account-onboarding-upgrade', 'edge', 'marketplace-switch'}:
            command(['docker', 'login', 'ghcr.io', '-u', cfg.ghcr_user, '--password-stdin'], input=cfg.ghcr_token)
        before = helpers.service_versions()
        marketplace_services = set()
        try:
            if args.mode == 'core':
                preflight(cfg, owner['node'])
                if slack_identity(core['slack_bot_token']) != owner['bot_user_id']:
                    raise RuntimeError('Bot identity changed')
                helpers.OWNERSHIP_DIR = STATE / 'core-ownership'
                helpers.ownership_guard(cfg, ROOT, ORG, CORE_IMAGE, core)
                scoped_helpers()
                command(['docker', 'pull', CORE_IMAGE])
                actual = command(['docker', 'run', '--rm', '--entrypoint', 'python', CORE_IMAGE,
                                  '-c', "import os;print(os.environ['HL_BUILD_SHA'])"]).strip()
                if actual != BUILD:
                    raise RuntimeError('Candidate build mismatch')
                command(['bash', str(ROOT / 'bin/provision.sh'), ORG, CORE_IMAGE], env=env)
                command(['psql', '-d', cfg.pg_admin_url, '-v', 'ON_ERROR_STOP=1', '-c',
                         'REVOKE CONNECT ON DATABASE hl_ola42test FROM PUBLIC;'])
                verify_core(cfg, core, env)
            elif args.mode == 'core-check':
                verify_core(cfg, core, env)
            elif args.mode == 'core-upgrade':
                if cards:
                    upgrade_cards(cfg, env, owner, core, edge)
                else:
                    upgrade_core(cfg, env, owner, core, edge, args.image, args.build)
            elif args.mode == 'recap-upgrade':
                upgrade_recap(cfg, env, owner, core, edge)
            elif args.mode in {'account-onboarding-inspect', 'account-onboarding-upgrade'}:
                module_path = ROOT / '.github/scripts/ola42-account-onboarding.py'
                module_spec = importlib.util.spec_from_file_location('account_onboarding', module_path)
                operator = importlib.util.module_from_spec(module_spec)
                module_spec.loader.exec_module(operator)
                if args.mode == 'account-onboarding-inspect':
                    operator.inspect_rollout(sys.modules[__name__], cfg, env, owner, core, edge)
                else:
                    operator.upgrade(
                        sys.modules[__name__], cfg, env, owner, core, edge,
                        args.image, args.build, args.webui,
                    )
            elif args.mode in {'marketplace-check', 'marketplace-switch'}:
                module_path = ROOT / '.github/scripts/stevin-marketplace-ola42.py'
                module_spec = importlib.util.spec_from_file_location('marketplace', module_path)
                operator = importlib.util.module_from_spec(module_spec)
                module_spec.loader.exec_module(operator)
                marketplace_services = operator.SWITCH_SERVICES
                operator.run(sys.modules[__name__], cfg, env, owner, core, args.mode)
            elif args.mode == 'admin-sign-in-check':
                check_admin_sign_in(cfg, env, owner, core, edge)
            elif args.mode == 'bot-token-revoke':
                revoke_previous_bot_token(owner, core)
            elif args.mode == 'bot-token-replace':
                replace_bot_token(cfg, env, owner, core, edge)
            elif args.mode == 'edge':
                preflight(cfg, owner['node'])
                guard_edge(cfg, owner)
                for name, value in edge.items():
                    secret_create(STACK + '_' + name, value)
                command(['docker', 'stack', 'deploy', '--with-registry-auth', '--resolve-image', 'never', '-c', '-', STACK],
                        input=json.dumps(stack(ROOT, owner['node'], owner['operation_id'])))
                helpers.verify_tasks(STACK + '_route-db', PG_IMAGE)
                helpers.verify_tasks(STACK + '_edge', EDGE_IMAGE)
                edge_cli(cfg, owner, ['db-init'])
                print('Dedicated edge deployed; route remains absent until explicit route mode')
            elif args.mode == 'route':
                verify(cfg, owner)
                edge_cli(cfg, owner, ['add-route', '--team-id', TEAM, '--instance-url', 'https://ola42test.stevin.app',
                                      '--key-ref', 'HLEDGE_KEY_OLA42TEST'])
                print('Only the approved Stevinhq route was activated')
                signed_probe(edge['signing_secret'])
            elif args.mode == 'pause':
                edge_cli(cfg, owner, ['set-status', '--team-id', TEAM, '--status', 'revoked'])
                print('Test ingress route revoked; data retained')
            elif args.mode in {'dedupe-replay', 'outbox-probe', 'approval-prepare', 'approval-audit'}:
                verify(cfg, owner)
                behavior_probe(cfg, owner, args.mode)
            elif args.mode == 'card-diagnose':
                diagnose_cards(cfg, core, env, owner)
            else:
                verify(cfg, owner)
                signed_probe(edge['signing_secret'])
        finally:
            if args.mode == 'account-onboarding-upgrade':
                allowed = {ORG + '_core', ORG + '_webui'}
            elif args.mode == 'marketplace-switch':
                allowed = marketplace_services
            elif cards:
                allowed = {ORG + '_core', STACK + '_edge'}
            elif args.mode in {'core', 'core-upgrade', 'recap-upgrade', 'bot-token-replace'}:
                allowed = {ORG + '_core'}
            elif args.mode == 'edge':
                allowed = ALLOWED - {ORG + '_core'}
            else:
                allowed = set()
            helpers.preserve_others(before, allowed)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:  # noqa: BLE001 - sanitize every CLI boundary failure; exit nonzero
        # Do not leak SDK/HTTP/subprocess bodies containing credentials or org data.
        detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print('OLA-42 operator failed: ' + detail, file=sys.stderr)
        raise SystemExit(1)
