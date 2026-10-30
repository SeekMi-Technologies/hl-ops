#!/usr/bin/env bash
# Sourced helper — slugs that name shared fleet infrastructure, never an org. Mirrors
# bot/orggen.py RESERVED (tests/test_reserved_slugs.py keeps the two equal). Every entry
# point that can tear an org down without the bot checks this: `traefik` as an org would
# `docker stack rm` the fleet-wide ingress.
HL_RESERVED_SLUGS="traefik embedder shared base bot hl www api main fleetbot postgres pgvector hl-edge connect sip"

# hl_refuse_reserved <slug> — exit 2 if the slug is reserved.
hl_refuse_reserved() {
  case " $HL_RESERVED_SLUGS " in
    *" $1 "*) echo "refusing: '$1' is reserved fleet infrastructure" >&2; exit 2 ;;
  esac
}
