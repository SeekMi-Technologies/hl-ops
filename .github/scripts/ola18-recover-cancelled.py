"""One-shot recovery of the cancelled, owned 41951212795 deployment CLI only."""
import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path

OLD = Path('/opt/hl-fleet/ola18/41951212795-1')
IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:1b98f667919e2c1414de8b30e37bfb98006bea215a68247265bf89745b633625'
ARGV = ['docker','stack','deploy','--with-registry-auth','--detach=false','--prune','-c','-','ola18test']


def matches(cwd, argv):
    return cwd == str(OLD) and argv == ARGV


def identity(proc):
    argv = (proc/'cmdline').read_bytes().decode().rstrip('\0').split('\0')
    cwd = str((proc/'cwd').resolve(strict=True))
    start = (proc/'stat').read_text().rsplit(')',1)[1].split()[19]
    return (start, cwd, argv)


def main():
    if sys.argv[1:] == ['--self-test']:
        assert matches(str(OLD), ARGV)
        assert not matches(str(OLD)+'-other', ARGV)
        assert not matches(str(OLD), ARGV[:-1]+['sandbox'])
        assert not matches(str(OLD), ['docker','service','update','ola18test_core'])
        print('Recovery scope negative cases passed')
        return
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0,str(root))
    from bot.config import load
    import importlib.util
    spec=importlib.util.spec_from_file_location('helpers',root/'.github/scripts/public-phone-operator.py')
    common=importlib.util.module_from_spec(spec);spec.loader.exec_module(common)
    cfg=load()
    fields=common.decrypt(root/'orgs/ola18test/secrets.enc',{**os.environ,'SOPS_AGE_KEY':cfg.age_key})
    expected={'org':'ola18test','image':IMAGE,'credential_fingerprint':hashlib.sha256((fields['pg_password']+':'+fields['jwt_secret']).encode()).hexdigest()}
    assert json.loads(Path('/opt/hl-fleet/ola18/ownership/ola18test.json').read_text()) == expected
    service=json.loads(common.command(['docker','service','inspect','ola18test_core']))[0]
    assert service['Spec']['TaskTemplate']['ContainerSpec']['Image'] == IMAGE
    before=common.service_versions()
    selected=[]
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            row=identity(proc)
            if matches(row[1],row[2]):selected.append((proc,row))
        except (OSError,ValueError,IndexError):continue
    assert len(selected) == 1, 'Expected exactly one cancelled deployment CLI'
    proc,row=selected[0]
    assert identity(proc) == row
    os.kill(int(proc.name),signal.SIGTERM)
    for _ in range(50):
        try:
            if identity(proc) != row:break
        except (OSError,ValueError,IndexError):break
        time.sleep(.1)
    else:raise RuntimeError('Owned deployment CLI did not terminate')
    common.preserve_others(before,{'ola18test_core'})
    print('OLA18_RECOVERY terminated only the cancelled old ola18test stack-deploy CLI',flush=True)


if __name__ == '__main__':
    try:main()
    except Exception as exc:
        print('OLA18_RECOVERY_FAILED '+type(exc).__name__,file=sys.stderr)
        sys.exit(2)
