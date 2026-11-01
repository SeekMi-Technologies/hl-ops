"""Read-only Linux lock ownership; never emit process arguments or environment."""
import json
import os
import re
from pathlib import Path


def describe(pid):
    proc = Path('/proc') / str(pid)
    item = {'pid': pid}
    try:
        item['command'] = (proc / 'comm').read_text().strip()
        args = (proc / 'cmdline').read_bytes().decode(errors='replace').replace('\x00', ' ')
        item['known_operation'] = next((name for name in (
            'voice-recording.py', 'public-phone-operator.py', 'deploy.sh', 'db-backup.sh',
            'db-restore.sh', 'upgrade.sh', 'bot.app') if name in args), 'other')
        run = re.search(r'/voice-recording/(\d+)-\d+/', args)
        if run:
            item['recording_run_id'] = run.group(1)
        status = (proc / 'status').read_text()
        item['parent_pid'] = int(re.search(r'^PPid:\s+(\d+)', status, re.MULTILINE).group(1))
        start = float((proc / 'stat').read_text().rsplit(')', 1)[1].split()[19])
        uptime = float(Path('/proc/uptime').read_text().split()[0])
        item['process_age_seconds'] = round(uptime - start / os.sysconf('SC_CLK_TCK'))
    except (OSError, ValueError, AttributeError) as exc:
        item['detail_error_type'] = type(exc).__name__
    return item


stat = Path('/opt/hl-fleet/.fleet-op.lock').stat()
holders = []
for line in Path('/proc/locks').read_text().splitlines():
    fields = line.split()
    if 'FLOCK' not in fields:
        continue
    index = fields.index('FLOCK')
    device = fields[index + 4].split(':')
    if (int(device[0], 16), int(device[1], 16), int(device[2])) != (os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino):
        continue
    item = describe(int(fields[index + 3]))
    item['waiting'] = '->' in fields
    holders.append(item)
result = {'fleet_lock_holders': holders}
if os.environ.get('FLEET_LOCK_SCAN_FDS') == '1':
    descriptors = []
    unreadable = 0
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            for fd in (proc / 'fd').iterdir():
                try:
                    target = fd.stat()
                    if (target.st_dev, target.st_ino) == (stat.st_dev, stat.st_ino):
                        item = describe(int(proc.name))
                        item['descriptor'] = int(fd.name)
                        descriptors.append(item)
                except OSError:
                    continue
        except OSError:
            unreadable += 1
    result['lock_descriptor_holders'] = descriptors
    result['unreadable_process_count'] = unreadable
print(json.dumps(result))
