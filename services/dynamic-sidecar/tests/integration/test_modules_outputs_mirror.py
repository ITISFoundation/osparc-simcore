# pylint: disable=redefined-outer-name
# pylint: disable=too-many-arguments
# pylint: disable=unused-argument

"""Output ports mirroring against the live storage service, PostgreSQL and RustFS

No part of the upload path is mocked: a real sidecar app uploads through
nodeports, storage and RustFS and commits the port values to the real database.
"""

import asyncio
import os
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Final
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from asgi_lifespan import LifespanManager
from common_library.json_serialization import json_dumps
from fastapi import FastAPI
from models_library.api_schemas_storage.storage_schemas import S3BucketName
from models_library.projects import ProjectID
from models_library.projects_nodes_io import NodeID
from models_library.services import ServiceOutput
from models_library.services_types import ServicePortKey
from models_library.users import UserID
from pydantic import TypeAdapter
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict, setenvs_from_dict
from pytest_simcore.helpers.postgres_tools import PostgresTestConfig
from servicelib.long_running_tasks.models import TaskProgress
from settings_library.rabbit import RabbitSettings
from settings_library.redis import RedisSettings
from simcore_postgres_database.models.comp_tasks import NodeClass, comp_tasks
from simcore_service_dynamic_sidecar.core.application import AppState, create_app
from simcore_service_dynamic_sidecar.core.settings import get_settings
from simcore_service_dynamic_sidecar.models.shared_store import STORE_FILE_NAME, get_shared_store
from simcore_service_dynamic_sidecar.modules.long_running_tasks import (
    push_user_services_output_ports,
)
from simcore_service_dynamic_sidecar.modules.nodeports import _KEY_VALUE_FILE_NAME
from simcore_service_dynamic_sidecar.modules.outputs import (
    OutputsMirror,
    create_file_port_uploader,
    get_outputs_mirror,
)
from simcore_service_dynamic_sidecar.modules.outputs._mirror_models import (
    UploadPortsFailedError,
)
from simcore_service_dynamic_sidecar.services.container_extensions import (
    create_output_dirs,
    toggle_ports_io,
)
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_delay, wait_fixed
from types_aiobotocore_s3 import S3Client
from yarl import URL

pytest_simcore_core_services_selection = [
    "migration",
    "postgres",
    "rabbit",
    "redis",
    "storage",
    "sto-worker",
]

pytest_simcore_ops_services_selection = [
    "s3-storage",
    "adminer",
]

_PORT_FILE_FIRST: Final[ServicePortKey] = "out_first_file"
_PORT_FILE_SECOND: Final[ServicePortKey] = "out_second_file"
_PORT_FILE_KEPT_EMPTY: Final[ServicePortKey] = "out_kept_empty_file"
_PORT_INTEGER: Final[ServicePortKey] = "out_integer"

_OUTPUT_PORTS_DEFS: Final[dict[ServicePortKey, dict[str, str]]] = {
    _PORT_FILE_FIRST: {
        "label": "first file output",
        "description": "first file output",
        "type": "data:*/*",
    },
    _PORT_FILE_SECOND: {
        "label": "second file output",
        "description": "second file output",
        "type": "data:*/*",
    },
    _PORT_FILE_KEPT_EMPTY: {
        "label": "file output kept empty",
        "description": "file output whose directory stays empty",
        "type": "data:*/*",
    },
    _PORT_INTEGER: {
        "label": "number output",
        "description": "number output",
        "type": "integer",
    },
}

_FILE_PORT_KEYS: Final[frozenset[ServicePortKey]] = frozenset(
    key for key, port_def in _OUTPUT_PORTS_DEFS.items() if port_def["type"].startswith("data:")
)

_FAST_QUIET_PERIOD: Final[timedelta] = timedelta(milliseconds=200)
_NO_SPONTANEOUS_UPLOADS: Final[timedelta] = timedelta(hours=1)

_UPLOAD_TIMEOUT: Final[timedelta] = timedelta(seconds=120)
_WAIT_INTERVAL_S: Final[float] = 0.2

_KEY_VALUES: Final[dict[ServicePortKey, int]] = {_PORT_INTEGER: 42}


@pytest.fixture
def mock_environment(
    mock_storage_check: None,
    mock_rabbit_check: None,
    redis_service: RedisSettings,
    rabbit_service: RabbitSettings,
    postgres_host_config: PostgresTestConfig,
    storage_endpoint: URL,
    s3_storage_settings_envs: EnvVarsDict,
    monkeypatch: pytest.MonkeyPatch,
    base_mock_envs: EnvVarsDict,
    user_id: UserID,
    project_id: ProjectID,
) -> EnvVarsDict:
    assert storage_endpoint.host

    envs: EnvVarsDict = {
        "STORAGE_HOST": storage_endpoint.host,
        "STORAGE_PORT": f"{storage_endpoint.port}",
        "DY_SIDECAR_USER_ID": f"{user_id}",
        "DY_SIDECAR_PROJECT_ID": f"{project_id}",
        "R_CLONE_PROVIDER": "RUSTFS",
        "DY_SIDECAR_CALLBACKS_MAPPING": "{}",
        "DY_SIDECAR_OUTPUTS_MIRROR_QUIET_PERIOD": f"PT{_FAST_QUIET_PERIOD.total_seconds()}S",
        "DY_SIDECAR_OUTPUTS_MIRROR_PERIODIC_CHECK_INTERVAL": "PT1H",
        **base_mock_envs,
    }

    setenvs_from_dict(monkeypatch, envs)
    return envs


@pytest.fixture(autouse=True)
def clear_cached_sidecar_settings() -> Iterator[None]:
    """Drop the cached settings around every test in this module

    Explicit injection is impractical: nodeports reads get_settings() by itself,
    so a cached instance would upload as the previous test's user, project and node.
    """
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def node_with_output_ports(postgres_db: sa.engine.Engine, project_id: ProjectID, node_id: NodeID) -> Iterator[None]:
    """Inject the comp_tasks row of a dynamic service with the tested outputs"""
    values = {
        "project_id": f"{project_id}",
        "node_id": f"{node_id}",
        "node_class": NodeClass.INTERACTIVE.value,
        "schema": {"inputs": {}, "outputs": _OUTPUT_PORTS_DEFS},
        "inputs": {},
        "outputs": {},
    }
    # pylint: disable=no-value-for-parameter
    with postgres_db.connect() as conn:
        conn.execute(sa.insert(comp_tasks).values(**values))

    yield

    with postgres_db.connect() as conn:
        conn.execute(
            sa.delete(comp_tasks).where(
                (comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_id == f"{node_id}")
            )
        )


def _service_outputs(port_defs: dict[ServicePortKey, dict[str, str]]) -> dict[ServicePortKey, ServiceOutput]:
    return {key: TypeAdapter(ServiceOutput).validate_python(def_) for key, def_ in port_defs.items()}


@pytest.fixture
def outputs_labels() -> dict[ServicePortKey, ServiceOutput]:
    return _service_outputs(_OUTPUT_PORTS_DEFS)


@pytest.fixture
def one_file_port_labels() -> dict[ServicePortKey, ServiceOutput]:
    return _service_outputs({_PORT_FILE_FIRST: _OUTPUT_PORTS_DEFS[_PORT_FILE_FIRST]})


@pytest.fixture
def create_sidecar_app(
    mock_environment: EnvVarsDict,
    mock_registry_service: AsyncMock,
    mock_core_rabbitmq: dict[str, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., AbstractAsyncContextManager[FastAPI]]:
    """Creates a sidecar app on the current environment, twice for a restart"""

    def _create(*, quiet_period: timedelta = _FAST_QUIET_PERIOD) -> AbstractAsyncContextManager[FastAPI]:
        monkeypatch.setenv("DY_SIDECAR_OUTPUTS_MIRROR_QUIET_PERIOD", f"PT{quiet_period.total_seconds()}S")

        @asynccontextmanager
        async def _app() -> AsyncIterator[FastAPI]:
            app = create_app()
            async with LifespanManager(app):
                yield app

        return _app()

    return _create


def _outputs_path(app: FastAPI) -> Path:
    outputs_path: Path = AppState(app).mounted_volumes.disk_outputs_path
    return outputs_path


def _write_file(directory: Path, name: str, content: bytes) -> Path:
    file_path = directory / name
    file_path.write_bytes(content)
    return file_path


def _delete_file(directory: Path, name: str) -> None:
    (directory / name).unlink()


_RANDOM_CHUNK_SIZE: Final[int] = 8 * 1024 * 1024


def _write_random_file(path: Path, size: int) -> Path:
    """Writes fully allocated incompressible bytes, no sparse hole and nothing to compress"""
    with path.open("wb") as file:
        written = 0
        while written < size:
            chunk = os.urandom(min(size - written, _RANDOM_CHUNK_SIZE))
            file.write(chunk)
            written += len(chunk)
    return path


def _node_prefix(project_id: ProjectID, node_id: NodeID) -> str:
    return f"{project_id}/{node_id}/"


def _expected_object_key(project_id: ProjectID, node_id: NodeID, port_key: ServicePortKey, port_dir: Path) -> str:
    """The storage key of this port content, a lone file keeps its name, see Port._set"""
    files = [entry for entry in port_dir.rglob("*") if entry.is_file()]
    assert files, f"no content to upload in {port_dir}"
    name = files[0].name if len(files) == 1 else f"{port_key}.zip"
    return f"{project_id}/{node_id}/outputs/{port_key}/{name}"


async def _list_object_keys(s3_client: S3Client, bucket_name: S3BucketName, prefix: str) -> list[str]:
    response = await s3_client.list_objects_v2(Bucket=bucket_name, Prefix=prefix)
    return sorted(content["Key"] for content in response.get("Contents", []) if "Key" in content)


async def _object_size(s3_client: S3Client, bucket_name: S3BucketName, key: str) -> int:
    response = await s3_client.head_object(Bucket=bucket_name, Key=key)
    size: int = response["ContentLength"]
    return size


async def _download(s3_client: S3Client, bucket_name: S3BucketName, key: str) -> bytes:
    response = await s3_client.get_object(Bucket=bucket_name, Key=key)
    body: bytes = await response["Body"].read()
    return body


def _port_values(postgres_db: sa.engine.Engine, project_id: ProjectID, node_id: NodeID) -> dict[str, Any]:
    with postgres_db.connect() as conn:
        row = conn.execute(
            sa.select(comp_tasks.c.outputs).where(
                (comp_tasks.c.project_id == f"{project_id}") & (comp_tasks.c.node_id == f"{node_id}")
            )
        ).one()
    outputs: dict[str, Any] = row.outputs or {}
    return outputs


def _port_object_key(
    postgres_db: sa.engine.Engine, project_id: ProjectID, node_id: NodeID, port_key: ServicePortKey
) -> str | None:
    """The storage key the DB says this port holds, None when the port holds nothing"""
    value = _port_values(postgres_db, project_id, node_id).get(port_key)
    if value is None:
        return None
    assert isinstance(value, dict)
    path: str = value["path"]
    return path


async def _wait_until_is_true(condition: Callable[[], Awaitable[bool]], *, within: timedelta) -> None:
    async for attempt in AsyncRetrying(
        stop=stop_after_delay(within.total_seconds()),
        wait=wait_fixed(_WAIT_INTERVAL_S),
        retry=retry_if_exception_type(AssertionError),
        reraise=True,
    ):
        with attempt:
            assert await condition(), f"condition still false after {within}"


async def _wait_for_port_value_at(
    postgres_db: sa.engine.Engine, project_id: ProjectID, node_id: NodeID, port_key: ServicePortKey, object_key: str
) -> None:
    # the DB commit closes an upload: once it lands, the object is stored

    async def _committed() -> bool:
        key = await asyncio.to_thread(_port_object_key, postgres_db, project_id, node_id, port_key)
        return key == object_key

    await _wait_until_is_true(_committed, within=_UPLOAD_TIMEOUT)


async def _wait_for_port_value_cleared(
    postgres_db: sa.engine.Engine, project_id: ProjectID, node_id: NodeID, port_key: ServicePortKey
) -> None:
    async def _cleared() -> bool:
        key = await asyncio.to_thread(_port_object_key, postgres_db, project_id, node_id, port_key)
        return key is None

    await _wait_until_is_true(_cleared, within=_UPLOAD_TIMEOUT)


async def _push(app: FastAPI) -> None:
    await push_user_services_output_ports(
        progress=TaskProgress.create(),
        app=app,
        outputs_mirror=get_outputs_mirror(app),
    )


def _drop_persisted_mirror_state(shared_store_dir: Path) -> None:
    """Let the next sidecar run start with no mirror state, the way a new run does"""
    (shared_store_dir / STORE_FILE_NAME).unlink()


async def test_enable_baselines_the_disk_and_an_unchanged_push_uploads_nothing(
    create_sidecar_app: Callable[..., AbstractAsyncContextManager[FastAPI]],
    node_with_output_ports: None,
    outputs_labels: dict[ServicePortKey, ServiceOutput],
    postgres_db: sa.engine.Engine,
    project_id: ProjectID,
    node_id: NodeID,
    s3_client: S3Client,
    bucket_name: S3BucketName,
):
    async with create_sidecar_app() as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=outputs_labels)
        _write_file(outputs_path / _PORT_FILE_FIRST, "first.txt", b"written before enabling")
        _write_file(outputs_path / _PORT_FILE_SECOND, "second.txt", b"also written before enabling")

        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)

        mirror: OutputsMirror = get_outputs_mirror(app)
        assert mirror.is_enabled
        assert set(mirror.non_file_port_keys) == {_PORT_INTEGER}
        assert set(get_shared_store(app).outputs_mirror_state.signatures) == _FILE_PORT_KEYS

        # the disk is the baseline, so an unchanged push has nothing to upload
        await _push(app)

        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == []
        assert _port_values(postgres_db, project_id, node_id) == {}


async def test_a_quiet_change_uploads_only_the_changed_port(
    create_sidecar_app: Callable[..., AbstractAsyncContextManager[FastAPI]],
    node_with_output_ports: None,
    outputs_labels: dict[ServicePortKey, ServiceOutput],
    postgres_db: sa.engine.Engine,
    project_id: ProjectID,
    node_id: NodeID,
    s3_client: S3Client,
    bucket_name: S3BucketName,
):
    async with create_sidecar_app() as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=outputs_labels)
        first_dir = outputs_path / _PORT_FILE_FIRST
        second_dir = outputs_path / _PORT_FILE_SECOND
        _write_file(first_dir, "first.txt", b"baseline first")
        _write_file(second_dir, "second.txt", b"baseline second")

        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)

        changed = b"changed once, after the mirror started"
        _write_file(first_dir, "first.txt", changed)

        expected_key = _expected_object_key(project_id, node_id, _PORT_FILE_FIRST, first_dir)
        await _wait_for_port_value_at(postgres_db, project_id, node_id, _PORT_FILE_FIRST, expected_key)

        assert await _download(s3_client, bucket_name, expected_key) == changed
        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == [expected_key]
        assert _port_object_key(postgres_db, project_id, node_id, _PORT_FILE_SECOND) is None


async def test_push_uploads_the_disk_of_every_port(
    create_sidecar_app: Callable[..., AbstractAsyncContextManager[FastAPI]],
    node_with_output_ports: None,
    outputs_labels: dict[ServicePortKey, ServiceOutput],
    postgres_db: sa.engine.Engine,
    project_id: ProjectID,
    node_id: NodeID,
    s3_client: S3Client,
    bucket_name: S3BucketName,
):
    async with create_sidecar_app(quiet_period=_NO_SPONTANEOUS_UPLOADS) as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=outputs_labels)
        first_dir = outputs_path / _PORT_FILE_FIRST
        second_dir = outputs_path / _PORT_FILE_SECOND
        _write_file(first_dir, "first.txt", b"baseline first")
        _write_file(second_dir, "second.txt", b"baseline second")

        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)

        changed_first = b"changed after enabling, never watched as quiet"
        _write_file(first_dir, "first.txt", changed_first)
        _delete_file(second_dir, "second.txt")
        renamed_second = b"renamed after enabling"
        _write_file(second_dir, "renamed.txt", renamed_second)
        _write_file(outputs_path, _KEY_VALUE_FILE_NAME, json_dumps(_KEY_VALUES).encode())

        await _push(app)

        first_key = _expected_object_key(project_id, node_id, _PORT_FILE_FIRST, first_dir)
        second_key = _expected_object_key(project_id, node_id, _PORT_FILE_SECOND, second_dir)
        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == [
            first_key,
            second_key,
        ]
        assert await _download(s3_client, bucket_name, first_key) == changed_first
        assert await _download(s3_client, bucket_name, second_key) == renamed_second
        assert _port_object_key(postgres_db, project_id, node_id, _PORT_FILE_FIRST) == first_key
        assert _port_object_key(postgres_db, project_id, node_id, _PORT_FILE_SECOND) == second_key
        assert _port_values(postgres_db, project_id, node_id)[_PORT_INTEGER] == _KEY_VALUES[_PORT_INTEGER]


async def test_emptying_a_port_clears_its_remote_copy_and_its_value(
    create_sidecar_app: Callable[..., AbstractAsyncContextManager[FastAPI]],
    node_with_output_ports: None,
    outputs_labels: dict[ServicePortKey, ServiceOutput],
    postgres_db: sa.engine.Engine,
    project_id: ProjectID,
    node_id: NodeID,
    s3_client: S3Client,
    bucket_name: S3BucketName,
):
    async with create_sidecar_app(quiet_period=_NO_SPONTANEOUS_UPLOADS) as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=outputs_labels)
        first_dir = outputs_path / _PORT_FILE_FIRST
        second_dir = outputs_path / _PORT_FILE_SECOND

        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)

        _write_file(first_dir, "first.txt", b"first content")
        second_content = b"second content"
        _write_file(second_dir, "second.txt", second_content)
        await _push(app)

        first_key = _expected_object_key(project_id, node_id, _PORT_FILE_FIRST, first_dir)
        second_key = _expected_object_key(project_id, node_id, _PORT_FILE_SECOND, second_dir)
        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == [
            first_key,
            second_key,
        ]

        _delete_file(first_dir, "first.txt")
        await _push(app)

        await _wait_for_port_value_cleared(postgres_db, project_id, node_id, _PORT_FILE_FIRST)
        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == [second_key]
        assert await _download(s3_client, bucket_name, second_key) == second_content


async def test_a_port_directory_removed_before_the_push_fails_it_and_keeps_the_remote_copy(
    create_sidecar_app: Callable[..., AbstractAsyncContextManager[FastAPI]],
    node_with_output_ports: None,
    outputs_labels: dict[ServicePortKey, ServiceOutput],
    postgres_db: sa.engine.Engine,
    project_id: ProjectID,
    node_id: NodeID,
    s3_client: S3Client,
    bucket_name: S3BucketName,
):
    async with create_sidecar_app(quiet_period=_NO_SPONTANEOUS_UPLOADS) as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=outputs_labels)
        first_dir = outputs_path / _PORT_FILE_FIRST
        second_dir = outputs_path / _PORT_FILE_SECOND
        second_content = b"second content"

        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)

        _write_file(first_dir, "first.txt", b"first content")
        _write_file(second_dir, "second.txt", second_content)
        await _push(app)

        first_key = _expected_object_key(project_id, node_id, _PORT_FILE_FIRST, first_dir)
        second_key = _expected_object_key(project_id, node_id, _PORT_FILE_SECOND, second_dir)
        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == [
            first_key,
            second_key,
        ]

        # a missing port directory fails the push instead of clearing the remote
        shutil.rmtree(second_dir)
        changed_first = b"changed while the other port directory vanished"
        _write_file(first_dir, "first.txt", changed_first)

        with pytest.raises(UploadPortsFailedError) as raised:
            await _push(app)

        assert raised.value.failed_port_keys == [_PORT_FILE_SECOND]
        assert await _download(s3_client, bucket_name, first_key) == changed_first
        assert await _download(s3_client, bucket_name, second_key) == second_content
        assert _port_object_key(postgres_db, project_id, node_id, _PORT_FILE_SECOND) == second_key
        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == [
            first_key,
            second_key,
        ]


async def test_a_port_that_started_empty_never_wipes_its_remote_copy(
    create_sidecar_app: Callable[..., AbstractAsyncContextManager[FastAPI]],
    node_with_output_ports: None,
    outputs_labels: dict[ServicePortKey, ServiceOutput],
    postgres_db: sa.engine.Engine,
    project_id: ProjectID,
    node_id: NodeID,
    s3_client: S3Client,
    bucket_name: S3BucketName,
    shared_store_dir: Path,
):
    """A run with no mirror state may not clear what an earlier run left behind

    The earlier run pushed one object and committed its value; the new run finds
    an empty port directory and no registered signature.
    """
    # the previous run ends with a push through the mirror, as a real stop does
    async with create_sidecar_app(quiet_period=_NO_SPONTANEOUS_UPLOADS) as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=outputs_labels)
        kept_empty_dir = outputs_path / _PORT_FILE_KEPT_EMPTY
        previous_content = b"left over from a finished session"

        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)

        _write_file(kept_empty_dir, "left_over.txt", previous_content)
        await _push(app)

    seeded_key = _expected_object_key(project_id, node_id, _PORT_FILE_KEPT_EMPTY, kept_empty_dir)
    assert _port_object_key(postgres_db, project_id, node_id, _PORT_FILE_KEPT_EMPTY) == seeded_key

    _drop_persisted_mirror_state(shared_store_dir)
    _delete_file(kept_empty_dir, "left_over.txt")

    async with create_sidecar_app(quiet_period=_NO_SPONTANEOUS_UPLOADS) as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=outputs_labels)
        first_dir = outputs_path / _PORT_FILE_FIRST
        mirror = get_outputs_mirror(app)
        assert not mirror.is_enabled
        assert get_shared_store(app).outputs_mirror_state.signatures == {}

        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)

        assert mirror.is_enabled

        _write_file(first_dir, "first.txt", b"only this port has content")
        await _push(app)

        first_key = _expected_object_key(project_id, node_id, _PORT_FILE_FIRST, first_dir)
        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == [
            first_key,
            seeded_key,
        ]
        assert await _download(s3_client, bucket_name, seeded_key) == previous_content
        assert _port_object_key(postgres_db, project_id, node_id, _PORT_FILE_KEPT_EMPTY) == seeded_key


async def test_a_change_made_while_the_sidecar_was_down_is_uploaded_on_restart(
    create_sidecar_app: Callable[..., AbstractAsyncContextManager[FastAPI]],
    node_with_output_ports: None,
    outputs_labels: dict[ServicePortKey, ServiceOutput],
    postgres_db: sa.engine.Engine,
    project_id: ProjectID,
    node_id: NodeID,
    s3_client: S3Client,
    bucket_name: S3BucketName,
):
    async with create_sidecar_app(quiet_period=_NO_SPONTANEOUS_UPLOADS) as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=outputs_labels)
        first_dir = outputs_path / _PORT_FILE_FIRST
        _write_file(first_dir, "first.txt", b"content of the running sidecar")

        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)
        await _push(app)

    # the sidecar is down, so no watcher sees these writes
    _delete_file(first_dir, "first.txt")
    written_while_down = b"content written while the sidecar was down"
    _write_file(first_dir, "written_while_down.txt", written_while_down)

    async with create_sidecar_app(quiet_period=_NO_SPONTANEOUS_UPLOADS) as app:
        assert get_outputs_mirror(app).is_enabled

        expected_key = _expected_object_key(project_id, node_id, _PORT_FILE_FIRST, first_dir)
        await _wait_for_port_value_at(postgres_db, project_id, node_id, _PORT_FILE_FIRST, expected_key)

        assert await _download(s3_client, bucket_name, expected_key) == written_while_down
        assert await _list_object_keys(s3_client, bucket_name, _node_prefix(project_id, node_id)) == [expected_key]


@dataclass(frozen=True, slots=True)
class _TimeBound:
    """Upper bounds in seconds, each several times the measured value"""

    enable: float
    push_unchanged: float
    upload: float


_MEBIBYTE: Final[int] = 1024 * 1024

_TIME_BOUNDS: Final[dict[int, _TimeBound]] = {
    64 * _MEBIBYTE: _TimeBound(enable=2, push_unchanged=2, upload=15),
    512 * _MEBIBYTE: _TimeBound(enable=4, push_unchanged=4, upload=25),
    4096 * _MEBIBYTE: _TimeBound(enable=30, push_unchanged=30, upload=180),
}


@pytest.mark.parametrize(
    "size",
    [
        pytest.param(64 * _MEBIBYTE, id="64 MiB"),
        pytest.param(512 * _MEBIBYTE, id="512 MiB"),
        pytest.param(4096 * _MEBIBYTE, id="4 GiB", marks=pytest.mark.heavy_load),
    ],
)
async def test_mirror_time_of_one_port_of_a_given_output_size(
    create_sidecar_app: Callable[..., AbstractAsyncContextManager[FastAPI]],
    node_with_output_ports: None,
    one_file_port_labels: dict[ServicePortKey, ServiceOutput],
    postgres_db: sa.engine.Engine,
    project_id: ProjectID,
    node_id: NodeID,
    s3_client: S3Client,
    bucket_name: S3BucketName,
    size: int,
):
    """Measures the mirror on one file output port holding `size` random bytes

    Measured on the development machine (single node swarm, RustFS on the same
    host, non-heavy cases together with the functional tests in 49 s):
    - 64 MiB:  baseline scan 0.03 s, push of an unchanged port 0.02 s, upload 2.6 s
    - 512 MiB: baseline scan 0.12 s, push of an unchanged port 0.11 s, upload 5.3 s
    - 4 GiB:   baseline scan 6.6 s, push of an unchanged port 6.5 s, upload 44.7 s

    The upload is timed on the mirror's own uploader, i.e. transfer plus DB
    commit, and the bounds are several times the measurements.
    """
    async with create_sidecar_app(quiet_period=_NO_SPONTANEOUS_UPLOADS) as app:
        outputs_path = _outputs_path(app)
        await create_output_dirs(app, outputs_labels=one_file_port_labels)
        first_dir = outputs_path / _PORT_FILE_FIRST
        blob = _write_random_file(first_dir / "blob.bin", size)

        started = time.perf_counter()
        await toggle_ports_io(app, enable_outputs=True, enable_inputs=False)
        enable_s = time.perf_counter() - started

        mirror = get_outputs_mirror(app)
        started = time.perf_counter()
        await mirror.push()
        push_unchanged_s = time.perf_counter() - started

        _write_random_file(blob, size)
        started = time.perf_counter()
        await create_file_port_uploader(app, asyncio.Lock())(_PORT_FILE_FIRST)
        upload_s = time.perf_counter() - started

        expected_key = _expected_object_key(project_id, node_id, _PORT_FILE_FIRST, first_dir)
        await _wait_for_port_value_at(postgres_db, project_id, node_id, _PORT_FILE_FIRST, expected_key)
        assert await _object_size(s3_client, bucket_name, expected_key) == size

        bound = _TIME_BOUNDS[size]
        assert enable_s < bound.enable, f"baseline scan of {size} bytes took {enable_s:.3f} s > {bound.enable} s"
        assert push_unchanged_s < bound.push_unchanged, (
            f"full re-hash of {size} bytes took {push_unchanged_s:.3f} s > {bound.push_unchanged} s"
        )
        assert upload_s < bound.upload, f"upload of {size} bytes took {upload_s:.3f} s > {bound.upload} s"
