"""Alembic process settings for the disposable catalog schema."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, event, pool

from harbor_ledger_memory.catalog.database import enable_sqlite_foreign_keys
from harbor_ledger_memory.catalog.models import Base

config = context.config

if config.config_file_name is not None:
    # disable_existing_loggers defaults to True in fileConfig, which
    # silences every logger that existed before this call — including
    # the harbor_ledger_memory package logger whose stdout handler
    # create_app installs for journald visibility. The ini only
    # configures alembic's own loggers; it must not disable the
    # application's.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations without creating a database connection."""

    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against the configured SQLite database."""

    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    event.listen(connectable, "connect", enable_sqlite_foreign_keys)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
