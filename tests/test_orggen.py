"""Fleet-bot org generation contracts that must stay secret-safe."""

from bot import orggen


def test_new_org_keeps_realtime_disabled_until_an_operator_adds_a_key():
    plaintext = orggen.SECRETS_TEMPLATE.format(
        jwt_secret="jwt",
        pg_password="pg",
        admin_email="owner@example.com",
        admin_password="admin",
    )

    assert "realtime_api_key=\n" in plaintext
    assert "sk-" not in plaintext
