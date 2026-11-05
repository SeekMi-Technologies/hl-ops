"""Read only the dedicated edge's mounted secrets; never log their values."""
import os
import sys
from pathlib import Path
from urllib.parse import quote


def environment(directory=Path('/run/secrets')):
    values = {}
    for name in ('signing_secret', 'envelope_key', 'route_db_password'):
        value = (directory / name).read_text().strip()
        if not value or '\n' in value:
            raise ValueError('Missing or invalid secret: ' + name)
        values[name] = value
    return {
        'HLEDGE_SLACK_SIGNING_SECRET': values['signing_secret'],
        'HLEDGE_KEY_OLA42TEST': values['envelope_key'],
        'HLEDGE_DATABASE_URL': 'postgresql://slackroute:'
        + quote(values['route_db_password'], safe='') + '@route-db:5432/slackroute',
        'HLEDGE_ORG_BASE_DOMAIN': 'stevin.app',
    }


if __name__ == '__main__':
    os.environ.update(environment())
    os.execvp('hl-edge', ['hl-edge', *(sys.argv[1:] or ['serve'])])
