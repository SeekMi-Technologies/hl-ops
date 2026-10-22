"""bin/_reserved.sh must name exactly bot/orggen.RESERVED.

The bot refuses reserved slugs itself; the shell copy guards the entry points that run
without it (deprovision.sh, ci-deprovision.sh, the deprovision workflow). A slug added to
one list and not the other would let `deprovision traefik` reach `docker stack rm`.
"""
import subprocess
from pathlib import Path

from bot import orggen

ROOT = Path(__file__).resolve().parent.parent
RESERVED_SH = ROOT / "bin" / "_reserved.sh"


def test_shell_list_matches_the_bot():
    out = subprocess.run(
        ["bash", "-c", f'source "{RESERVED_SH}"; echo "$HL_RESERVED_SLUGS"'],
        capture_output=True, text=True, check=True).stdout
    assert set(out.split()) == orggen.RESERVED


def test_refuses_a_reserved_slug_and_passes_an_org():
    def check(slug: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", f'source "{RESERVED_SH}"; hl_refuse_reserved "$1"; echo ok', "_", slug],
            capture_output=True, text=True)
    refused = check("traefik")
    assert refused.returncode == 2 and "reserved" in refused.stderr
    assert check("acme").stdout.strip() == "ok"
