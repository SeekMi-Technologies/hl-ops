"""hl fleet bot — the ops-facing Slack bot that onboards and upgrades Hidden Layer orgs.

One small always-on Swarm service on the manager. It is the interactive front door to the
fleet powers that already live in this repo (bin/provision.sh, bin/deploy.sh): an allowlisted
operator says `deploy <org>` in the ops channel, confirms a card, and the bot generates the
org dir, pushes it (audit trail), and runs provision.sh locally. See README §G.
"""
