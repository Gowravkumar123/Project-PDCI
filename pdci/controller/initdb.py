"""Initialise the controller database: create a dedicated DB and its tables.

Normal controller startup calls ``Base.metadata.create_all`` which creates any
*missing* tables. It never alters a table that already exists - SQLAlchemy has
no auto-migration. So when PDCI shares a database with another app (or an older
PDCI schema), a name clash like an incompatible ``tasks`` table makes queries
fail with ``UndefinedColumn``.

The clean, non-destructive fix is to give PDCI its **own database** on the same
server. This utility does that and creates the tables in it:

    # create a new database "pdci" next to the one in PDCI_DATABASE_URL,
    # then create all PDCI tables inside it:
    python -m pdci.controller.initdb --create-db pdci

    # just (re)create any missing tables in the database the URL points at:
    python -m pdci.controller.initdb

    # DROP every PDCI table in the target DB then recreate (destroys their data):
    python -m pdci.controller.initdb --drop

After --create-db, point the controller at the new database by setting the
printed PDCI_DATABASE_URL (same server/credentials, new database name).

The source URL is read from PDCI_DATABASE_URL (via ControllerSettings) unless
--database-url is given. Bare postgresql:// / postgres:// URLs are pinned to the
psycopg v3 driver, exactly as the running controller does.
"""

from __future__ import annotations

import argparse
import re
import sys

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from ..config import ControllerSettings
from .db import _validate_schema_name, normalize_database_url
from .models import Base


def _mask(url) -> str:
    """Render a URL with the password hidden."""
    try:
        return make_url(str(url)).render_as_string(hide_password=True)
    except Exception:
        return str(url)


def _validate_db_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(
            f"Invalid database name {name!r}: use letters, digits and underscores "
            "only (must start with a letter or underscore)."
        )
    return name


def _create_database(source_url: str, new_db: str) -> str:
    """Create ``new_db`` on the same server as ``source_url``; return its URL.

    CREATE DATABASE cannot run inside a transaction, so we connect in AUTOCOMMIT
    to the server's existing database (the one in ``source_url``). For Neon, the
    transaction *pooler* endpoint rejects CREATE DATABASE, so we use the direct
    endpoint (host without the ``-pooler`` suffix) for this one statement.
    """
    _validate_db_name(new_db)
    src = make_url(normalize_database_url(source_url))

    admin = src
    host = src.host or ""
    if "-pooler" in host:
        direct = host.replace("-pooler", "", 1)
        print(f"Neon pooler detected; using direct endpoint for CREATE DATABASE: {direct}")
        admin = admin.set(host=direct)

    admin_engine = create_engine(
        admin, isolation_level="AUTOCOMMIT", pool_pre_ping=True, future=True
    )
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": new_db}
            ).scalar()
            if exists:
                print(f'Database "{new_db}" already exists; leaving it as is.')
            else:
                print(f'Creating database "{new_db}" ...')
                conn.execute(text(f'CREATE DATABASE "{new_db}"'))
    finally:
        admin_engine.dispose()

    return str(src.set(database=new_db))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pdci.controller.initdb",
        description="Create the PDCI database and its tables.",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Override PDCI_DATABASE_URL (e.g. a Neon/RDS connection string).",
    )
    parser.add_argument(
        "--create-db",
        metavar="NAME",
        default=None,
        help="Create a new database NAME on the same server, then build tables in it.",
    )
    parser.add_argument(
        "--schema",
        default=None,
        help="Place PDCI tables in this PostgreSQL schema (default: PDCI_DB_SCHEMA).",
    )
    parser.add_argument(
        "--drop",
        action="store_true",
        help="DROP all PDCI tables in the target DB first, then recreate.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt for --drop (for non-interactive use).",
    )
    args = parser.parse_args(argv)

    settings = ControllerSettings()
    source_url = normalize_database_url(args.database_url or settings.database_url)

    # Step 1 (optional): create a brand-new database to avoid collisions.
    target_url = source_url
    if args.create_db:
        target_url = _create_database(source_url, args.create_db)

    print(f"Target database: {_mask(target_url)}")

    is_sqlite = target_url.startswith("sqlite")
    engine = create_engine(target_url, pool_pre_ping=True, future=True)

    # Optional schema isolation (second line of defence against clashes).
    schema = (args.schema if args.schema is not None else settings.db_schema or "").strip()
    if schema and not is_sqlite:
        _validate_schema_name(schema)
        with engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        engine = engine.execution_options(schema_translate_map={None: schema})
        print(f"Using schema: {schema}")

    known = set(Base.metadata.tables.keys())
    existing = set(inspect(engine).get_table_names(schema=schema or None))
    print(f"PDCI tables defined in models : {len(known)}")
    print(f"Already present in target     : {sorted(known & existing) or '(none)'}")

    if args.drop:
        doomed = sorted(known & existing)
        if doomed and not args.yes:
            print(
                "\nAbout to DROP and recreate these tables (all rows lost):\n  "
                + ", ".join(doomed)
            )
            reply = input("Type 'yes' to proceed: ").strip().lower()
            if reply != "yes":
                print("Aborted - nothing changed.")
                return 1
        print("Dropping PDCI tables ...")
        Base.metadata.drop_all(engine)

    print("Creating tables from current models ...")
    Base.metadata.create_all(engine)

    after = set(inspect(engine).get_table_names(schema=schema or None))
    print(f"Tables now present            : {sorted(known & after)}")
    engine.dispose()

    if args.create_db:
        print("\nDone. Point the controller at the new database by setting:")
        print(f"  PDCI_DATABASE_URL={_mask(target_url)}")
        print("(use the real password in your .env, not the masked value above)")
    else:
        print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
