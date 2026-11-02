"""The bot must name the host Traefik actually routes for an org (hl-ops #160).

It used to print https://<org>.hl.<FLEETBOT_DOMAIN> for every org, while render.py serves
an org at <org>.<[deploy].domain or base.toml [fleet].domain>.
"""

import re
from pathlib import Path

import pytest

from bot import gitops, orggen

ROOT = Path(__file__).resolve().parent.parent


def _repo(tmp_path: Path, fleet_domain: str | None = "stevin.app") -> Path:
    fleet = f'[fleet]\ndomain = "{fleet_domain}"\n' if fleet_domain else "[fleet]\n"
    (tmp_path / "base.toml").write_text(fleet, encoding="utf-8")
    return tmp_path


def _org(repo: Path, org: str, config: str) -> None:
    (repo / "orgs" / org).mkdir(parents=True)
    (repo / "orgs" / org / "config.toml").write_text(config, encoding="utf-8")


def test_org_without_own_domain_uses_fleet_domain(tmp_path):
    repo = _repo(tmp_path)
    _org(repo, "kuei", "[env]\n[deploy]\nimage_channel = \"main\"\n")
    assert gitops.org_url(repo, "kuei") == "https://kuei.stevin.app"


def test_org_own_domain_wins(tmp_path):
    repo = _repo(tmp_path)
    _org(repo, "acme", '[deploy]\ndomain = "hl.olatech.ai"\n')
    assert gitops.org_url(repo, "acme") == "https://acme.hl.olatech.ai"


def test_org_not_yet_created_lands_on_fleet_domain(tmp_path):
    # The deploy confirm card is posted before orgs/<org> exists.
    assert gitops.org_url(_repo(tmp_path), "newco") == "https://newco.stevin.app"


def test_missing_fleet_domain_is_visible_not_silent(tmp_path):
    # Same placeholder render.py/deploy.sh use, so a broken base.toml shows up in chat.
    assert gitops.org_url(_repo(tmp_path, None), "newco") == "https://newco.<DOMAIN>"


@pytest.mark.parametrize("org", sorted(p.name for p in (ROOT / "orgs").iterdir()
                                       if (p / "config.toml").exists()))
def test_every_live_org_matches_render(org):
    """The bot and render.py agree on the public URL of every org in this repo."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("hl_render", ROOT / "bin" / "render.py")
    render = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(render)
    fleet = render._load_toml(ROOT / "base.toml").get("fleet", {})
    org_deploy = render._load_toml(ROOT / "orgs" / org / "config.toml").get("deploy", {})
    domain = org_deploy.get("domain", fleet.get("domain", "<DOMAIN>"))
    expected = render._merge_env(org, domain)["HL_PUBLIC_URL"]
    org_env = render._load_toml(ROOT / "orgs" / org / "config.toml").get("env", {})
    if "HL_PUBLIC_URL" in org_env:
        pytest.skip(f"{org} pins its own HL_PUBLIC_URL")
    assert gitops.org_url(ROOT, org) == expected


def test_new_org_cors_origin_is_its_real_host():
    rendered = orggen.CONFIG_TEMPLATE.format(org="newco", domain="stevin.app", github_repo="")
    assert re.search(r'^HL_CORS_ORIGINS = "https://newco\.stevin\.app"$', rendered, re.M)
