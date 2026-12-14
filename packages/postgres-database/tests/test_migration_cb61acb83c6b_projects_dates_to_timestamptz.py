# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

"""Tests the migration converting `projects.creation_date` and
`projects.last_change_date` from `timestamp without time zone` to
`timestamp with time zone`, interpreting the stored naive values as UTC.

testing
    packages/postgres-database/src/simcore_postgres_database/migration/versions/cb61acb83c6b_projects_creation_date_last_change_date_to_.py

revision = "cb61acb83c6b"
down_revision = "0dbbba5fcbcb"
"""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
import simcore_postgres_database.cli
import sqlalchemy as sa
from faker import Faker
from pytest_simcore.helpers import postgres_tools
from simcore_postgres_database.models.projects import projects

_PREVIOUS_REVISION = "0dbbba5fcbcb"
_STORABLE = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC).replace(tzinfo=None)  # naive UTC instant, stored pre-migration


@pytest.fixture
def sync_engine(sync_engine: sa.engine.Engine, db_metadata: sa.MetaData) -> Iterator[sa.engine.Engine]:
    # EXTENDS sync_engine fixture to prepare alembic and clear pre-created tables
    db_metadata.drop_all(sync_engine)

    assert simcore_postgres_database.cli.discover.callback
    assert simcore_postgres_database.cli.upgrade.callback

    dsn = sync_engine.url
    simcore_postgres_database.cli.discover.callback(
        user=dsn.username,
        password=dsn.password,
        host=dsn.host,
        database=dsn.database,
        port=dsn.port,
    )

    yield sync_engine

    postgres_tools.force_drop_all_tables(sync_engine)


def _get_column_info(conn: sa.Connection, column: str) -> tuple[str, str | None]:
    return conn.execute(
        sa.text(
            "SELECT data_type, column_default FROM information_schema.columns "
            "WHERE table_name = 'projects' AND column_name = :column"
        ),
        {"column": column},
    ).one()


@pytest.mark.parametrize("column", ["creation_date", "last_change_date"])
def test_projects_dates_migration_to_timestamptz(sync_engine: sa.engine.Engine, faker: Faker, column: str):
    assert simcore_postgres_database.cli.upgrade.callback
    assert simcore_postgres_database.cli.downgrade.callback

    simcore_postgres_database.cli.upgrade.callback(_PREVIOUS_REVISION)

    project_uuid = faker.uuid4()

    with sync_engine.connect() as conn:
        for col in ("creation_date", "last_change_date"):
            assert _get_column_info(conn, col)[0] == "timestamp without time zone"

        conn.execute(
            sa.text(
                "INSERT INTO projects (uuid, name, description, type, published, hidden, product_name, "
                "creation_date, last_change_date) "
                "VALUES (:uuid, :name, :description, :type, false, false, 'osparc', "
                ":creation_date, :last_change_date)"
            ),
            {
                "uuid": project_uuid,
                "name": faker.job(),
                "description": faker.text(),
                "type": "STANDARD",
                "creation_date": _STORABLE,
                "last_change_date": _STORABLE,
            },
        )
        conn.commit()

        # the upgrade converts the columns, keeping the stored instants and defaults
        simcore_postgres_database.cli.upgrade.callback("head")

        for col in ("creation_date", "last_change_date"):
            data_type, column_default = _get_column_info(conn, col)
            assert data_type == "timestamp with time zone"
            assert column_default is not None
            assert "now()" in column_default

        # `AT TIME ZONE 'UTC'` renders the instant independently of the session timezone
        stored = conn.execute(
            sa.select(sa.literal_column(f"{column} AT TIME ZONE 'UTC'"))
            .select_from(sa.table("projects"))
            .where(sa.column("uuid") == project_uuid)
        ).scalar_one()
        assert stored == _STORABLE

        # the model reads the instant back bound to UTC
        model_value = conn.execute(sa.select(projects.c[column]).where(projects.c.uuid == project_uuid)).scalar_one()
        assert model_value == _STORABLE.replace(tzinfo=UTC)

        # the downgrade restores the naive columns without shifting the instants
        conn.commit()  # release the read transaction so ALTER TABLE is not blocked
        simcore_postgres_database.cli.downgrade.callback(_PREVIOUS_REVISION)

        assert _get_column_info(conn, column)[0] == "timestamp without time zone"
        restored = conn.execute(
            sa.select(sa.column(column)).where(sa.column("uuid") == project_uuid).select_from(sa.table("projects"))
        ).scalar_one()
        assert restored == _STORABLE

        conn.rollback()
