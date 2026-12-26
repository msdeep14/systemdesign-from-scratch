#!/bin/bash
set -e

echo ">>> Configuring Primary Node for Replication..."

# Configure postgresql.conf for streaming replication and query statistics
if ! grep -qxF "shared_preload_libraries = 'pg_stat_statements'" "${PGDATA}/postgresql.conf"; then
    cat >> "${PGDATA}/postgresql.conf" <<EOF
wal_level = replica
max_wal_senders = 10
max_replication_slots = 10
shared_preload_libraries = 'pg_stat_statements'
pg_stat_statements.track = all
EOF
fi

# Create a dedicated replication user idempotently (initdb already runs this script on fresh volumes)
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    DO \$\$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'replicator') THEN
            CREATE USER replicator WITH REPLICATION ENCRYPTED PASSWORD 'replicator_password';
        END IF;
    END
    \$\$;
EOSQL

# Allow the replication user to connect from any IP (in the docker network)
if ! grep -qxF "host replication replicator all md5" "${PGDATA}/pg_hba.conf"; then
    echo "host replication replicator all md5" >> "${PGDATA}/pg_hba.conf"
fi

echo ">>> Primary Node configured."
