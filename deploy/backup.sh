#!/bin/sh
set -eu
umask 077

if [ "$#" -ne 1 ] || [ ! -d "$1" ]; then
    echo "Использование: $0 /путь/к/смонтированному/хранилищу" >&2
    exit 2
fi
destination=$(cd "$1" && pwd)
cd "$(dirname "$0")/.."
stamp=$(date -u +%Y%m%dT%H%M%SZ)
scratch=$(mktemp -d "$destination/.desk-copy.XXXXXX")
staging="/data/.backup-${scratch##*.}.sqlite3"

cleanup() {
    docker compose exec -T app rm -f "$staging" >/dev/null 2>&1 || true
    rm -rf "$scratch"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

docker compose exec -T app python -m desk backup "$staging"
docker compose cp "app:$staging" "$scratch/desk.sqlite3"
chmod 600 "$scratch/desk.sqlite3"
target="$destination/desk-$stamp.sqlite3"
mv -n "$scratch/desk.sqlite3" "$target"
if [ -e "$scratch/desk.sqlite3" ]; then
    echo "Копия с такой отметкой времени уже существует." >&2
    exit 1
fi
printf '%s\n' "$target"
