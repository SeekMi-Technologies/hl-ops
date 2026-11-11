"""Prompt the operator and submit only SOPS ciphertext to the fixed test secret."""

import getpass
from pathlib import Path
import re
import subprocess
import sys


def main():
    if not sys.stdin.isatty():
        raise SystemExit('Run this command in an interactive terminal.')
    token = getpass.getpass('New Ola SSO Test Bot User OAuth Token (input hidden): ').strip()
    if not re.fullmatch(r'xoxb-[a-zA-Z0-9-]+', token):
        raise SystemExit('Expected the Bot User OAuth Token from Ola SSO Test.')
    root = Path(__file__).resolve().parents[2]
    encrypted = subprocess.run(['sops', '--encrypt', '--input-type', 'dotenv', '--output-type', 'dotenv',
        '--filename-override', 'secrets.plain.env', '/dev/stdin'], cwd=root,
        input=f'bot_token={token}\n', text=True, capture_output=True)
    if encrypted.returncode or not encrypted.stdout.startswith('bot_token=ENC['):
        raise SystemExit('SOPS encryption failed. Nothing was sent.')
    subprocess.run(['gh', 'secret', 'set', 'OLA42_SLACK_BOT_TOKEN_NEXT_SOPS',
        '-R', 'SeekMi-Technologies/hl-ops', '--env', 'production'], input=encrypted.stdout, text=True, check=True)
    print('Encrypted replacement staged for ola42test.')


if __name__ == '__main__':
    main()
