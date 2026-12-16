#!/usr/bin/env bash
#
# db_backup_sanitize.sh — санитайзер дампа БД перед выдачей разработчикам.
#
# Использование:
#   scripts/db_backup_sanitize.sh <input.sql.gz> <output.sql.gz>
#
# Что вычищается:
#   * все данные django_session (в них лежат сырые DLSID-токены dl.gsu.by);
#   * учётки staff/superuser (auth_user.is_staff OR is_superuser): строки
#     удаляются целиком, ссылки на них в остальных таблицах обнуляются
#     (nullable FK) либо зависимые строки удаляются (NOT NULL FK: m2m-связи,
#     личные модели, закрепления, гранты, внешние/гостевые аккаунты и т.п.).
#
# Реализация: дамп восстанавливается во временную БД в контейнере БД,
# чистится SQL-запросом и заново выгружается pg_dump. Это надёжнее текстовой
# правки COPY-блоков и заодно проверяет, что входной дамп вообще разворачивается.

set -euo pipefail

if [ "$#" -ne 2 ]; then
    echo "Usage: $0 <input.sql.gz> <output.sql.gz>" >&2
    exit 1
fi

IN_FILE="$1"
OUT_FILE="$2"
DB_CONTAINER="${DB_CONTAINER:-dl_ai_db}"
DB_USER="${DB_USER:-vlad}"
ADMIN_DB="${DB_ADMIN_DB:-postgres}"
TMP_DB="dl_ai_sanitize_$$"
TMP_OUT="${OUT_FILE}.tmp.$$"

cleanup() {
    rm -f "$TMP_OUT"
    docker exec "$DB_CONTAINER" psql -U "$DB_USER" -d "$ADMIN_DB" \
        -v ON_ERROR_STOP=1 -q \
        -c "DROP DATABASE IF EXISTS \"$TMP_DB\";" \
        >/dev/null 2>&1 || true
}
trap cleanup EXIT

[ -s "$IN_FILE" ] || { echo "FATAL: входной файл пуст/отсутствует: $IN_FILE" >&2; exit 1; }
gzip -t "$IN_FILE" || { echo "FATAL: gzip -t не прошёл: $IN_FILE" >&2; exit 1; }

echo "[sanitize] create temp db $TMP_DB"
docker exec "$DB_CONTAINER" psql -U "$DB_USER" -d "$ADMIN_DB" \
    -v ON_ERROR_STOP=1 -q \
    -c "DROP DATABASE IF EXISTS \"$TMP_DB\";" \
    >/dev/null
docker exec "$DB_CONTAINER" psql -U "$DB_USER" -d "$ADMIN_DB" \
    -v ON_ERROR_STOP=1 -q \
    -c "CREATE DATABASE \"$TMP_DB\";" \
    >/dev/null

echo "[sanitize] restore $IN_FILE → $TMP_DB"
gunzip -c "$IN_FILE" | docker exec -i "$DB_CONTAINER" psql -U "$DB_USER" -d "$TMP_DB" \
    -v ON_ERROR_STOP=1 -q -f - >/dev/null

echo "[sanitize] clean sessions and admin accounts"
docker exec -i "$DB_CONTAINER" psql -U "$DB_USER" -d "$TMP_DB" \
    -v ON_ERROR_STOP=1 -q -f - >/dev/null <<'SQL'
DELETE FROM django_session;

DO $$
DECLARE
    rec RECORD;
BEGIN
    CREATE TEMP TABLE _admin_ids ON COMMIT DROP AS
        SELECT id FROM auth_user WHERE is_superuser OR is_staff;

    -- Дочерние строки личных AI-моделей, принадлежащих админам (у
    -- shared_with NOT NULL FK на модель — удаляем до самих моделей).
    IF to_regclass('public.ai_ai_user_model_shared_with') IS NOT NULL
       AND to_regclass('public.ai_ai_user_model') IS NOT NULL THEN
        EXECUTE $sql$
            DELETE FROM ai_ai_user_model_shared_with
            WHERE aiusermodel_id IN (
                SELECT id FROM ai_ai_user_model
                WHERE user_id IN (SELECT id FROM _admin_ids)
            )
        $sql$;
    END IF;

    -- Все FK на auth_user: nullable → NULL, NOT NULL → удалить зависимые строки.
    FOR rec IN
        SELECT DISTINCT tc.table_name, kcu.column_name, c.is_nullable
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
        JOIN information_schema.constraint_column_usage ccu
          ON tc.constraint_name = ccu.constraint_name
         AND tc.table_schema = ccu.table_schema
        JOIN information_schema.columns c
          ON c.table_schema = tc.table_schema
         AND c.table_name = tc.table_name
         AND c.column_name = kcu.column_name
        WHERE tc.constraint_type = 'FOREIGN KEY'
          AND tc.table_schema = 'public'
          AND ccu.table_name = 'auth_user'
    LOOP
        IF rec.is_nullable = 'YES' THEN
            EXECUTE format(
                'UPDATE %I SET %I = NULL WHERE %I IN (SELECT id FROM _admin_ids)',
                rec.table_name, rec.column_name, rec.column_name
            );
        ELSE
            EXECUTE format(
                'DELETE FROM %I WHERE %I IN (SELECT id FROM _admin_ids)',
                rec.table_name, rec.column_name
            );
        END IF;
    END LOOP;

    DELETE FROM auth_user WHERE id IN (SELECT id FROM _admin_ids);
END $$;
SQL

echo "[sanitize] verify temp db"
CHECKS="$(docker exec "$DB_CONTAINER" psql -U "$DB_USER" -d "$TMP_DB" -At -v ON_ERROR_STOP=1 -c \
    "SELECT (SELECT count(*) FROM auth_user WHERE is_superuser OR is_staff) || '|' || (SELECT count(*) FROM django_session);")"
if [ "$CHECKS" != "0|0" ]; then
    echo "FATAL: после чистки остались админы/сессии: $CHECKS" >&2
    exit 1
fi

echo "[sanitize] dump $TMP_DB → $OUT_FILE"
docker exec "$DB_CONTAINER" pg_dump -U "$DB_USER" -d "$TMP_DB" --no-owner --no-acl \
    | gzip > "$TMP_OUT"
gzip -t "$TMP_OUT"
mv -f "$TMP_OUT" "$OUT_FILE"
echo "[sanitize] done: $OUT_FILE"
