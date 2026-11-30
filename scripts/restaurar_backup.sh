#!/bin/bash
# Restaura en el stack local un respaldo del servidor: el .zip de Odoo (dump.sql + filestore, formato de la seccion
# «Base de datos» del asistente) y el .dump de Traccar (pg_dump -Fc). Borra el DWH y el staging para que el ETL los
# reconstruya desde cero con los datos restaurados.
#
#   ./scripts/restaurar_backup.sh backups/odoo_<db>_<fecha>.zip backups/traccar_<fecha>.dump
#
# Reemplaza las bases locales: haga antes un respaldo si las necesita (scripts/backup.sh).
set -euo pipefail

ZIP_ODOO="${1:?Uso: $0 <respaldo_odoo.zip> <respaldo_traccar.dump>}"
DUMP_TRACCAR="${2:?Uso: $0 <respaldo_odoo.zip> <respaldo_traccar.dump>}"
ODOO_DB="${ODOO_DB:-logistica_dev}"
TRACCAR_DB_USER="${TRACCAR_DB_USER:-traccar}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "=== Deteniendo los servicios que usan las bases ==="
docker compose stop odoo traccar etl-scheduler ml-programado agente seed 2>/dev/null || true
docker compose up -d db
until docker compose exec -T db pg_isready -U odoo -d postgres >/dev/null 2>&1; do sleep 2; done

echo "=== Odoo ($ODOO_DB) ==="
unzip -q -o "$ZIP_ODOO" -d "$TMP/odoo"
docker compose exec -T db psql -U odoo -d postgres -v ON_ERROR_STOP=1 -q \
  -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('$ODOO_DB','traccar','logistica_dwh','logistica_staging') AND pid <> pg_backend_pid();" \
  -c "DROP DATABASE IF EXISTS \"$ODOO_DB\";" \
  -c "CREATE DATABASE \"$ODOO_DB\" OWNER odoo;"
docker compose exec -T db psql -U odoo -d "$ODOO_DB" -q -v ON_ERROR_STOP=1 < "$TMP/odoo/dump.sql" >/dev/null
if [ -d "$TMP/odoo/filestore" ]; then
  echo "    filestore"
  # En Git Bash (Windows) la ruta local se pasa en formato Windows y se desactiva la conversion de rutas de MSYS.
  ORIGEN="$TMP/odoo/filestore"
  command -v cygpath >/dev/null 2>&1 && ORIGEN="$(cygpath -m "$ORIGEN")"
  MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps --user root -v "$ORIGEN:/restaurar:ro" \
    --entrypoint /bin/bash odoo -c \
    "rm -rf /var/lib/odoo/filestore/$ODOO_DB && mkdir -p /var/lib/odoo/filestore \
     && cp -r /restaurar /var/lib/odoo/filestore/$ODOO_DB && chown -R odoo:odoo /var/lib/odoo/filestore"
fi

echo "=== Traccar ==="
docker compose exec -T db psql -U odoo -d postgres -v ON_ERROR_STOP=1 -q \
  -c "DROP DATABASE IF EXISTS traccar;" -c "CREATE DATABASE traccar OWNER \"$TRACCAR_DB_USER\";"
docker compose exec -T db pg_restore -U odoo -d traccar --no-owner --role="$TRACCAR_DB_USER" < "$DUMP_TRACCAR"

echo "=== DWH y staging (el ETL los vuelve a crear) ==="
docker compose exec -T db psql -U odoo -d postgres -v ON_ERROR_STOP=1 -q \
  -c "DROP DATABASE IF EXISTS logistica_dwh;" -c "DROP DATABASE IF EXISTS logistica_staging;"

echo "=== Levantando el stack ==="
docker compose up -d
echo "Listo. Cuando Odoo este sano: docker compose --profile etl run --rm etl run --mode full"
