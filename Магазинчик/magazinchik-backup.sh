
#!/bin/bash
set -Eeuo pipefail

umask 077

APP_DIR="/var/www/magazinchik/current"
BACKUP_DIR="/var/backups/magazinchik"

if [ ! -f /etc/magazinchik.env ]; then
    echo "ERROR: Environment file not found"
    exit 1
fi

set -a
. /etc/magazinchik.env
set +a

if [ -z "${DATABASE_URL:-}" ]; then
    echo "ERROR: DATABASE_URL is empty"
    exit 1
fi

mkdir -p "$BACKUP_DIR"

DATE_TAG="$(date +%Y-%m-%d_%H-%M-%S)"
DB_FILE="$BACKUP_DIR/database-$DATE_TAG.dump"
UPLOADS_FILE="$BACKUP_DIR/uploads-$DATE_TAG.tar.gz"

cd "$APP_DIR"

echo "Starting database backup..."
pg_dump "$DATABASE_URL" -Fc -f "$DB_FILE"

echo "Starting uploads backup..."
tar -czf "$UPLOADS_FILE" static/uploads

echo "Removing backups older than 30 days..."
find "$BACKUP_DIR" -type f \( -name 'database-*.dump' -o -name 'uploads-*.tar.gz' \) -mtime +30 -delete

echo "Backup completed:"
ls -lh "$DB_FILE" "$UPLOADS_FILE"
