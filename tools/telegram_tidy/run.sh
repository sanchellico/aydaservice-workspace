#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -d .venv ]]; then
  python3 -m venv .venv
  .venv/bin/pip install -q telethon pyyaml
fi
case "${1:-}" in
  contacts)
    shift
    exec .venv/bin/python contacts_clean.py "$@"
    ;;
esac
exec .venv/bin/python organize.py "$@"