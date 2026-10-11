import json
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_larry2_client_delegation_keeps_phone_and_org_isolation() -> None:
    config = tomllib.loads((ROOT / "orgs/larry2/config.toml").read_text())
    rendered = subprocess.run(
        [sys.executable, "bin/render.py", "larry2", "test:tag"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    core = json.loads(rendered.stdout)["services"]["core"]
    env = core["environment"]
    assert env["HL_DEPLOYMENT_LABEL"] == "Larry-2.2"
    assert env["HL_WEB_LIVE_PROTOCOL"] == "live"
    assert env["HL_WEB_LIVE_DELEGATION"] == "client"
    assert env["HL_REALTIME_MODEL"] == "gpt-realtime-2.1"
    assert env["HL_PHONE_PUBLIC_ORIGIN"] == "https://larry2.hl.olatech.ai"
    assert env["HL_TENANT_ID"] == "larry2"
    assert env["HL_PG_DBNAME"] == "hl_larry2"
    assert env["HL_FEISHU_APP_NAME"] == "Larry-2"
    assert core["image"] == "test:tag"
    assert core["deploy"]["update_config"]["order"] == "stop-first"
    assert config["deploy"]["image_channel"] == "org"
