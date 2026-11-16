"""Render the reviewed opt-in settings for the single Slack onboarding pilot."""

import argparse
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ORG = "slackonboardtest"
TEAM = "T0C14QNCM43"


def render(source: str, app_id: str, webui_image: str) -> str:
    if not re.fullmatch(r"A[A-Z0-9]+", app_id):
        raise ValueError("Expected the Slack app ID from the managed test app")
    if not re.fullmatch(r"ghcr\.io/seekmi-technologies/stevin-webui@sha256:[0-9a-f]{64}", webui_image):
        raise ValueError("Expected the reviewed Stevin web UI image by digest")
    parsed = tomllib.loads(source)
    deploy = parsed["deploy"]
    if deploy.get("image_channel") != "org" or deploy.get("artifact_store") != "disabled":
        raise ValueError("Expected the isolated org image and artifact opt-out")
    if deploy.get("webui") or "webui_image" in deploy:
        raise ValueError("This isolated org already has a sidecar override")
    before, match, after = source.partition("[deploy]\n")
    if not match:
        raise ValueError("Missing the pilot deployment block")
    env = (
        'HL_SLACK_MANAGED_INSTALL_ENABLED = "true"\n'
        f'HL_SLACK_TEAM_ID = "{TEAM}"\n'
        f'HL_SLACK_API_APP_ID = "{app_id}"\n'
        'HL_RESOURCE_SECRET_PROVIDER = "deployment"\n'
        "HL_RESOURCE_SECRET_ENCRYPT_IDS = '[\"channel:managed:slack\"]'\n\n"
    )
    merged = before + env + match + f'webui = true\nwebui_image = "{webui_image}"\n' + after
    tomllib.loads(merged)
    return merged


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--webui-image", required=True)
    args = parser.parse_args()
    source = (ROOT / "orgs" / ORG / "config.toml").read_text()
    print(render(source, args.app_id, args.webui_image), end="")
