"""Fleet-bot org generation contracts that must stay secret-safe."""

import pytest

from bot import orggen


def test_new_org_keeps_realtime_disabled_until_an_operator_adds_a_key():
    plaintext = orggen.SECRETS_TEMPLATE.format(
        jwt_secret="jwt",
        pg_password="pg",
        admin_email="owner@example.com",
        admin_password="admin",
    )

    assert "realtime_api_key=\n" in plaintext
    assert "blob_access_key=\n" in plaintext and "blob_secret_key=\n" in plaintext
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
