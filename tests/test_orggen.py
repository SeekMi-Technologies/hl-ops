"""Fleet-bot org generation contracts that must stay secret-safe."""

import pytest

from bot import orggen


def test_new_org_never_copies_the_shared_voice_value_into_org_secrets():
    plaintext = orggen.SECRETS_TEMPLATE.format(
        jwt_secret="jwt",
        resource_secret_key="key",
        pg_password="pg",
        admin_email="owner@example.com",
        admin_password="admin",
    )

    assert "realtime_api_key=\n" in plaintext
    assert "resource_secret_key=key\n" in plaintext
    assert "sk-" not in plaintext


@pytest.mark.parametrize("slug", ["acme", "a1", "chillbot2", "a" * 30])
def test_new_org_slug_accepts_the_cross_system_safe_subset(tmp_path, slug):
    orggen.validate_slug(slug, tmp_path)


@pytest.mark.parametrize(
    "slug",
    [
        "chillbot-ab",  # HIDE memory collection rejects hyphens.
        "chillbot_ab",  # deprovision uses underscore as its resource separator.
        "Ateam",
        "a",
        "a" * 31,
    ],
)
def test_new_org_slug_rejects_names_unsafe_for_downstream_consumers(tmp_path, slug):
    with pytest.raises(orggen.OrgGenError, match="2-30 lowercase letters/digits"):
        orggen.validate_slug(slug, tmp_path)


def test_legacy_hyphen_slug_stays_addressable_for_cleanup():
    assert orggen.SLUG_RE.fullmatch("legacy-org")
    assert not orggen.NEW_ORG_SLUG_RE.fullmatch("legacy-org")


def test_an_onboard_that_would_outgrow_the_shared_postgres_is_refused(tmp_path):
    """The fleet went 15 -> 27 cores in eleven days of bot onboards while max_connections
    stayed put (#81). The bot is where the count moves, so the bot is where it is refused —
    before any file is written."""
    import shutil
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    (tmp_path / "bin").mkdir()
    for name in ("render.py", "hl-entry.sh"):
        shutil.copy(root / "bin" / name, tmp_path / "bin" / name)
    (tmp_path / "base.toml").write_text(
        '[fleet]\npg_max_connections = 46\npg_reserved_connections = 30\n'
        '[env]\nHL_PG_POOL_MAX = "4"\nHL_MEM0_PG_MAX = "3"\n', encoding="utf-8")
    for org in ("alpha", "beta"):
        (tmp_path / "orgs" / org).mkdir(parents=True)
        (tmp_path / "orgs" / org / "config.toml").write_text("[env]\n", encoding="utf-8")

    with pytest.raises(orggen.OrgGenError, match="54 > max_connections 46"):
        orggen.generate(repo_dir=tmp_path, org="gamma", domain="example.test",
                        admin_email="owner@example.com", github_repo="")
    assert not (tmp_path / "orgs" / "gamma").exists()

    orggen.check_pg_budget(tmp_path, "beta")  # an existing org re-checked still fits: 2 x 8 + 30
