"""Provision the dashboard's least-privilege PostgreSQL login."""

import os

import psycopg2
from psycopg2 import sql


def main() -> None:
    admin_user = os.environ["POSTGRES_ADMIN_USER"]
    reader_user = os.environ["DASHBOARD_DB_USER"]
    reader_password = os.environ["DASHBOARD_DB_PASSWORD"]
    if not reader_password:
        raise ValueError("DASHBOARD_DB_PASSWORD must not be empty")
    if reader_user == admin_user:
        raise ValueError("DASHBOARD_DB_USER must be different from POSTGRES_ADMIN_USER")

    connection = psycopg2.connect(
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
        dbname=os.environ["POSTGRES_DB"],
        user=admin_user,
        password=os.environ["POSTGRES_ADMIN_PASSWORD"],
        connect_timeout=10,
        application_name="walking-fed-dashboard-init",
    )
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (reader_user,))
            role_exists = cursor.fetchone() is not None
            role_statement = "ALTER ROLE {}" if role_exists else "CREATE ROLE {}"
            cursor.execute(
                sql.SQL(role_statement + " WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                       "NOREPLICATION PASSWORD {}").format(
                    sql.Identifier(reader_user),
                    sql.Literal(reader_password),
                )
            )
            cursor.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(os.environ["POSTGRES_DB"]),
                    sql.Identifier(reader_user),
                )
            )

            for schema_name in ("gold", "silver"):
                schema = sql.Identifier(schema_name)
                reader = sql.Identifier(reader_user)
                cursor.execute(
                    sql.SQL("CREATE SCHEMA IF NOT EXISTS {} AUTHORIZATION {}").format(
                        schema,
                        sql.Identifier(admin_user),
                    )
                )
                cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, reader))
                cursor.execute(
                    sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema, reader)
                )
                cursor.execute(
                    sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} "
                            "GRANT SELECT ON TABLES TO {}").format(
                        sql.Identifier(admin_user),
                        schema,
                        reader,
                    )
                )
    finally:
        connection.close()

    print(f"Configured read-only dashboard role {reader_user!r}")


if __name__ == "__main__":
    main()
