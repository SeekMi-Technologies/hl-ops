"""Dedicated Slack ingress and private route DB. No shared edge modifications."""
import hashlib
from pathlib import Path

CORE_IMAGE = 'ghcr.io/seekmi-technologies/hidden-layer@sha256:a669ea4e2ff7112923499caed185b0f1fe720f3a00ada83fc80ec1c4ee36d081'
BUILD = '317c9218e109542f678bce4887df9efb620c9268'
EDGE_IMAGE = 'ghcr.io/seekmi-technologies/hl-edge@sha256:dee22b84651f9f98abf9982bd0754fb2dda5536fedd0a2c9b5964276a3427ddc'
PG_IMAGE = 'postgres@sha256:e0e53cfa0884f3cc216a621033e4f38dceb49e52218ac77facc8e48f02973093'
ORG = 'ola42test'
STACK = 'ola42edge'
TEAM = 'T0CEVA9UKS4'
APP = 'A0CET35TMSR'
CLIENT = '12505349971888.12503107939909'
ROUTER_LABEL = 'traefik.http.routers.ola42edge.rule'
PREVIOUS_RULE = 'Host(`ola42edge.stevin.app`) && (Path(`/slack/events`) || Path(`/healthz`))'
INTERACTION_RULE = ('Host(`ola42edge.stevin.app`) && '
                    '(Path(`/slack/events`) || Path(`/slack/interactions`) || Path(`/healthz`))')


def stack(root: Path, node: str, owner: str, *, stack_name: str = STACK, edge_image: str = EDGE_IMAGE):
    entry = root / 'services/slack-acceptance/entry.py'
    name = 'entry_' + hashlib.sha256(entry.read_bytes()).hexdigest()[:12]
    def deploy(reserve):
        return {
            'replicas': 1,
            'labels': {'ola42.owner': owner},
            'placement': {'constraints': [f'node.hostname=={node}']},
            'resources': {'limits': {'memory': '256M'}, 'reservations': {'memory': reserve}},
            'restart_policy': {'condition': 'any', 'delay': '5s'},
            'update_config': {'order': 'stop-first', 'failure_action': 'pause'},
        }
    edge = {
        'image': edge_image, 'entrypoint': ['python', '/edge/entry.py'], 'command': ['serve'],
        'read_only': True, 'environment': {'PYTHONDONTWRITEBYTECODE': '1'},
        'networks': ['traefik', 'routes'],
        'configs': [{'source': name, 'target': '/edge/entry.py'}],
        'secrets': [{'source': stack_name + '_' + key, 'target': key}
                    for key in ('signing_secret', 'envelope_key', 'route_db_password')],
        'deploy': deploy('64M'),
    }
    edge['deploy']['labels'].update({
        'traefik.enable': 'true', 'traefik.swarm.network': 'traefik-public',
        f'traefik.http.routers.{stack_name}.rule': INTERACTION_RULE.replace(STACK, stack_name),
        f'traefik.http.routers.{stack_name}.entrypoints': 'websecure',
        f'traefik.http.routers.{stack_name}.tls': 'true',
        f'traefik.http.services.{stack_name}.loadbalancer.server.port': '8090',
    })
    return {
        'version': '3.8',
        'services': {
            'edge': edge,
            'route-db': {
                'image': PG_IMAGE, 'networks': ['routes'],
                'environment': {'POSTGRES_DB': 'slackroute', 'POSTGRES_USER': 'slackroute',
                                'POSTGRES_PASSWORD_FILE': '/run/secrets/route_db_password'},
                'secrets': [{'source': stack_name + '_route_db_password', 'target': 'route_db_password'}],
                'volumes': ['routes:/var/lib/postgresql/data'],
                'healthcheck': {'test': ['CMD-SHELL', 'pg_isready -U slackroute -d slackroute'],
                                'interval': '5s', 'timeout': '3s', 'retries': 12},
                'deploy': deploy('128M'),
            },
        },
        'networks': {'traefik': {'external': True, 'name': 'traefik-public'},
                     'routes': {'driver': 'overlay', 'internal': True, 'labels': {'ola42.owner': owner}}},
        'volumes': {'routes': {'labels': {'ola42.owner': owner}}},
        'configs': {name: {'file': str(entry)}},
        'secrets': {stack_name + '_' + key: {'external': True}
                    for key in ('signing_secret', 'envelope_key', 'route_db_password')},
    }
