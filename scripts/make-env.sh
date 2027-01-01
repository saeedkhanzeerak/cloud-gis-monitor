#!/usr/bin/env bash
# Create .env from .env.example, with a random value for every empty secret.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ! -e .env ]] || { echo ".env exists already; not changing it" >&2 && exit 1; }

umask 077
while IFS= read -r line; do
    if [[ $line =~ ^[A-Z_]+=$ ]]; then
        line+=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
    fi
    printf '%s\n' "$line"
done <.env.example >.env
echo "Created .env with new secrets. Keep a copy somewhere safe: backups need POSTGRES_PASSWORD." >&2
