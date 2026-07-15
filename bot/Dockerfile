# Fleet bot image. Build from the hl-ops repo ROOT (the bot imports as a package and
# provision/deploy scripts come from the repo the bot clones at runtime):
#   docker build -f bot/Dockerfile -t ghcr.io/seekmi-technologies/hl-fleet-bot:<sha> .
FROM python:3.12-slim

ARG SOPS_VERSION=3.9.4
ARG DOCKER_CLI_VERSION=27.5.1

# git+ssh: push org dirs · psql: provision.sh DB steps · curl: deploy.sh smoke ·
# docker CLI (client only — the socket is mounted): secrets/stack/service/manifest.
RUN apt-get update && apt-get install -y --no-install-recommends \
        git openssh-client postgresql-client curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL -o /usr/local/bin/sops \
        "https://github.com/getsops/sops/releases/download/v${SOPS_VERSION}/sops-v${SOPS_VERSION}.linux.amd64" \
    && chmod +x /usr/local/bin/sops \
    && curl -fsSL "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz" \
        | tar -xz --strip-components=1 -C /usr/local/bin docker/docker

COPY bot/requirements.txt /app/bot/requirements.txt
RUN pip install --no-cache-dir -r /app/bot/requirements.txt

COPY bot /app/bot
WORKDIR /app

CMD ["python", "-m", "bot.app"]
