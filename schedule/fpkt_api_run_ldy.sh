#!/usr/bin/env bash
export FPKT_PRODUCTS=ldy
exec bash "$(dirname -- "$0")/fpkt_api_run_all.sh" "$@"
