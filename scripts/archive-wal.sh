#!/usr/bin/env bash
# PostgreSQL calls this for each finished WAL file:  archive_command = 'archive-wal.sh %p %f'
# It must return 0 only when the file is safely stored; otherwise PostgreSQL tries again.
set -euo pipefail

source=$1
target="${BACKUP_ROOT:-/backups}/wal/$2"
# History files (with a dot in the name) stay plain text, because base-backup.sh reads them.
[[ $2 == *.* ]] || target+=.gz

umask 077
mkdir -p "$(dirname "$target")"

same_content() {
    if [[ $target == *.gz ]]; then
        gunzip -c "$target" | cmp -s - "$source"
    else
        cmp -s "$target" "$source"
    fi
}

if [[ -e $target ]]; then
    # After a crash PostgreSQL may send the same file twice. Different content under the same
    # name means that two servers share this archive, and must never overwrite anything.
    same_content && exit 0
    echo "archive-wal: $target exists with different content" >&2
    exit 1
fi

if [[ $target == *.gz ]]; then
    gzip -c "$source" >"$target.partial"
else
    cp "$source" "$target.partial"
fi
sync "$target.partial"
mv "$target.partial" "$target"
sync "$(dirname "$target")"
