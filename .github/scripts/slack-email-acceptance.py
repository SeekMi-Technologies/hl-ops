"""Provision one disposable org for the reviewed Slack login candidate."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE = Path('/opt/hl-fleet/slack-email-acceptance/state')
ORG = 'slackemailtest'
URL = f'https://{ORG}.stevin.app'
BUILD = '4d399a69cec492c53b5a83a1a89c2d9d3ad90089'
IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:299baa706c7fbd1c7d820ece70be7423a3e14b852631863e30dd7f1f87f3ebeb'
SLACK_CLIENT = '12505349971888.12503107939909'
MAILBOX_HASH = '7173c2043f8a93d1c970e6350f2a60b78f4d6721293a34dbf2da429ad581e20a'

spec = importlib.util.spec_from_file_location('ops_helpers', ROOT / '.github/scripts/public-phone-operator.py')
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)
command = ops.command


def sql(url, query):
    return command(['psql', '-X', '-At', '-v', 'ON_ERROR_STOP=1', '-d', url, '-c', query]).strip()


def select_worker(cfg, base):
    sys.path.insert(0, str(ROOT / 'bin'))
    import render

    error = render.pg_budget(ROOT, new_orgs=(ORG,))
    if error:
        raise RuntimeError(error)
    service_ids = command(['docker', 'service', 'ls', '-q']).split()
    services = json.loads(command(['docker', 'service', 'inspect', *service_ids]))
    live_limit = int(sql(cfg.pg_admin_url, 'SHOW max_connections;'))
    budget = int(base['fleet']['pg_reserved_connections'])
    budget += render._pg_core_ceiling(base['env'])
    for service in services:
        if service['Spec']['Name'].endswith('_core') and service['Spec']['Name'] != ORG + '_core':
            container = service['Spec']['TaskTemplate']['ContainerSpec']
            budget += render._pg_core_ceiling(dict(value.split('=', 1) for value in container['Env']))
    if budget > live_limit:
        raise RuntimeError('The running fleet does not have enough PostgreSQL capacity')
    if not cfg.node_ssh_key_path:
        raise RuntimeError('Worker diagnostics are unavailable')
    disk = int(command(['df', '-Pk', '/opt/hl-fleet']).splitlines()[-1].split()[3])
    if disk < 5 * 1024**2:
        raise RuntimeError('Manager needs 5 GiB free')
    manager_memory = next(int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()
                          if line.startswith('MemAvailable:'))
    if manager_memory < 640 * 1024:
        raise RuntimeError('Manager needs 640 MiB available memory')
    node_ids = command(['docker', 'node', 'ls', '-q']).split()
    nodes = json.loads(command(['docker', 'node', 'inspect', *node_ids]))
    workers = []
    for node in nodes:
        if (node['Spec']['Role'] != 'worker' or node['Spec']['Availability'] != 'active'
                or node['Status']['State'] != 'ready' or node['Spec'].get('Labels', {}).get('landlock') != 'true'):
            continue
        stats = command(['ssh', '-n', '-i', str(cfg.node_ssh_key_path), '-o', 'BatchMode=yes',
                         '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=yes',
                         '-o', f'UserKnownHostsFile={cfg.node_known_hosts_path}',
                         f'{cfg.node_ssh_user}@{node["Status"]["Addr"]}',
                         "df -Pk /var/lib/docker | awk 'NR==2 {print $4}'; awk '/MemAvailable:/ {print $2}' /proc/meminfo"])
        disk, memory = map(int, stats.split())
        if disk >= 5 * 1024**2 and memory >= 3 * 1024**2:
            workers.append((memory, node['Description']['Hostname']))
    if not workers:
        raise RuntimeError('No eligible worker has enough disk and memory')
    return max(workers)[1]


def install_shared_guards(base, env):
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
    secret_script = ROOT / 'bin/secrets.sh'
    shutil.copyfile(secret_script, secret_script.with_name('secrets.canonical.sh'))
    secret_script.write_text('''#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  shared|shared-live) exit 0 ;;
  org) [[ "${2:-}" == slackemailtest ]] || exit 2 ;;
  *) exit 2 ;;
esac
source "$(dirname "${BASH_SOURCE[0]}")/secrets.canonical.sh"
''')
    (ROOT / 'bin/_disk.sh').write_text('''hl_disk_preflight() {
  local kb
  kb="$(df -Pk /opt/hl-fleet | awk 'NR==2 {print $4}')"
  [[ "$kb" =~ ^[0-9]+$ ]] && (( kb >= 5 * 1024 * 1024 ))
}
''')
    names = set(command(['docker', 'secret', 'ls', '--format', '{{.Name}}']).splitlines())
    if not ({'smtp_google_username', 'smtp_google_password'} <= names
            or {'smtp_username', 'smtp_password'} <= names):
        raise RuntimeError('No existing fleet SMTP secret pair is available')
    command(['bash', str(embedder), base['fleet']['embedder_image']], env=env)


def prepare_org(image, mailbox, node, env):
    orgdir = ROOT / 'orgs' / ORG
    orgdir.mkdir()
    if not STATE.exists():
        credentials = ops.decrypt(ROOT / 'test-app.enc', env)
        secret = credentials.get('client_secret', '')
        if not re.fullmatch(r'[a-zA-Z0-9]+', secret):
            raise RuntimeError('The approved Slack test app secret is unavailable')
        fields = {'jwt_secret': secrets.token_hex(32), 'pg_password': secrets.token_hex(24),
                  'admin_email': mailbox, 'admin_password': secrets.token_urlsafe(32),
                  'slack_client_id': SLACK_CLIENT, 'slack_client_secret': secret}
        plain = ''.join(f'{name}={value}\n' for name, value in fields.items())
        cipher = command(['sops', '--encrypt', '--filename-override', 'secrets.plain.env',
                          '--input-type', 'dotenv', '--output-type', 'dotenv', '/dev/stdin'],
                         input=plain, env=env, cwd=ROOT)
        staging = Path(tempfile.mkdtemp(prefix='prepare-', dir=STATE.parent))
        try:
            (staging / 'core.enc').write_text(cipher)
            (staging / 'image').write_text(image)
            staging.rename(STATE)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    if (STATE / 'image').read_text() != image:
        raise RuntimeError('The test namespace belongs to a different candidate')
    fields = ops.decrypt(STATE / 'core.enc', env)
    if fields.get('admin_email') != mailbox:
        raise RuntimeError('The test namespace belongs to a different mailbox')
    shutil.copyfile(STATE / 'core.enc', orgdir / 'secrets.enc')
    (orgdir / 'config.toml').write_text(f'''[env]
HL_CORS_ORIGINS = "{URL}"
HL_SLACK_EMAIL_LINK_ENABLED = "true"
HL_SLACK_BOT_ENABLED = "false"
HL_WA_ENABLED = "false"
HL_WEB_LIVE_ENABLED = "false"
HL_PHONE_LIVE_ENABLED = "false"
HL_PHONE_SIP_ENABLED = "false"
HL_PHONE_VERIFICATION_ENABLED = "false"
HL_REALTIME_AUDIO_RECORDING_ENABLED = "false"
HL_CODE_EXEC_ENABLED = "false"

[deploy]
domain = "stevin.app"
image_channel = "org"
node_hostname = {json.dumps(node)}
''')
    return fields


def main():
    image, = sys.argv[1:]
    mailbox = sys.stdin.readline().strip().lower()
    if image != IMAGE or hashlib.sha256(mailbox.encode()).hexdigest() != MAILBOX_HASH:
        raise RuntimeError('The CI-built candidate and the approved Gmail mailbox are required')
    sys.path.insert(0, str(ROOT))
    from bot import config, images, provisioner

    cfg = dataclasses.replace(config.load(), repo_dir=ROOT)
    if cfg.dry_run or (ROOT / 'orgs' / ORG).exists():
        raise RuntimeError('Unexpected dry run or tracked test org')
    base = tomllib.loads((ROOT / 'base.toml').read_text())
    env = {**os.environ, 'SOPS_AGE_KEY': cfg.age_key}
    with tempfile.TemporaryDirectory(prefix='registry-', dir=ROOT) as home:
        os.environ['HOME'] = home
        os.environ['DOCKER_CONFIG'] = str(Path(home) / '.docker')
        asyncio.run(images.verify_pullable(cfg, image))
        command(['docker', 'pull', image])
        actual = command(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python', image,
                          '-c', "import os; print(os.environ['HL_BUILD_SHA'])"]).strip()
        if actual != BUILD:
            raise RuntimeError('Candidate image does not contain the reviewed HIDE build')
        print('Candidate image verified', flush=True)
        # Acquire the same fleet mutex before checking the namespace and live capacity.
        with open('/opt/hl-fleet/.fleet-op.lock', 'a') as lock:
            subprocess.run(['flock', '--wait', '900', str(lock.fileno())], pass_fds=(lock.fileno(),), check=True)
            node = select_worker(cfg, base)
            install_shared_guards(base, env)
            fields = prepare_org(image, mailbox, node, env)
            ops.OWNERSHIP_DIR = STATE.parent / 'ownership'
            ops.ownership_guard(cfg, ROOT, ORG, image, fields)
            print(f'Capacity and namespace verified for {ORG}', flush=True)
            before = ops.service_versions()
            provision_env = {**env, **cfg.contabo_env, 'HOME': home, 'DOCKER_CONFIG': os.environ['DOCKER_CONFIG'],
                             'PG_ADMIN_URL': cfg.pg_admin_url, 'PG_HOST': cfg.pg_host, 'PG_PORT': cfg.pg_port,
                             'HL_FLEET_LOCK_HELD': '1'}
            try:
                command(['bash', str(ROOT / 'bin/provision.sh'), ORG, image], env=provision_env, cwd=ROOT)
                ops.verify_tasks(ORG + '_core', image)
                sql(cfg.pg_admin_url, f'REVOKE CONNECT ON DATABASE "hl_{ORG}" FROM PUBLIC;')
            finally:
                ops.preserve_others(before, {ORG + '_core'})
    for path in ('readyz', 'version'):
        request = urllib.request.Request(f'{URL}/{path}', headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.load(response)
        if path == 'version' and payload.get('build') != BUILD:
            raise RuntimeError('The public URL is serving a different build')
    db_url = f'{cfg.pg_admin_url.rsplit("/", 1)[0]}/hl_{ORG}'
    account = sql(db_url, f"SELECT id FROM person WHERE email='{mailbox}' AND role='owner' "
                  "AND status='active' AND login_enabled_at IS NOT NULL AND NOT EXISTS "
                  "(SELECT 1 FROM user_identities WHERE provider='slack');")
    if not re.fullmatch(r'[a-f0-9]{32}', account):
        raise RuntimeError('Expected one eligible owner and zero Slack links')
    print(json.dumps({'url': URL, 'build': BUILD, 'image': image, 'unbound_person_id': account}), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Provider, database and subprocess errors can include credentials.
        print(f'Slack email acceptance provisioning failed ({type(exc).__name__})', file=sys.stderr)
        sys.exit(1)
