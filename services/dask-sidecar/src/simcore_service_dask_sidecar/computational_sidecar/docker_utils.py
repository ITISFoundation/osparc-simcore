import asyncio
import contextlib
import datetime
import functools
import logging
import re
import socket
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
)
from pathlib import Path
from pprint import pformat
from typing import Any, Final, cast

import aiofiles
import aiofiles.tempfile
import aiohttp
import arrow
from aiodocker import Docker, DockerError
from aiodocker.containers import DockerContainer
from aiodocker.volumes import DockerVolume
from common_library.async_tools import cancel_wait_task, iter_with_timeout
from dask_task_models_library.container_tasks.docker import DockerBasicAuth
from dask_task_models_library.container_tasks.errors import ServiceTimeoutLoggingError
from dask_task_models_library.container_tasks.protocol import (
    ContainerCommands,
    ContainerEnvsDict,
    ContainerImage,
    ContainerLabelsDict,
    ContainerTag,
    LogFileUploadURL,
)
from models_library.services_resources import BootMode
from models_library.utils.labels_annotations import OSPARC_LABEL_PREFIXES, from_labels
from packaging import version
from pydantic import ByteSize, TypeAdapter
from servicelib.logging_utils import (
    LogLevelInt,
    LogMessageStr,
    guess_message_log_level,
    log_catch,
    log_context,
)
from servicelib.progress_bar import ProgressBarData
from settings_library.s3 import S3Settings

from ..settings import ApplicationSettings
from ..utils.dask import TaskPublisher
from ..utils.encryption import TransferEncryptionSettings
from ..utils.files import push_file_to_remote
from .constants import LEGACY_SERVICE_LOG_FILE_NAME
from .models import (
    LEGACY_INTEGRATION_VERSION,
    ContainerHostConfig,
    DockerContainerConfig,
    ImageLabels,
)
from .task_shared_volume import TaskSharedVolumes

_logger = logging.getLogger(__name__)
LogPublishingCB = Callable[[LogMessageStr, LogLevelInt], Coroutine[Any, Any, None]]


async def create_container_config(
    *,
    docker_registry: str,
    image: ContainerImage,
    tag: ContainerTag,
    command: ContainerCommands,
    comp_volume_mount_point: str,
    boot_mode: BootMode,
    task_max_resources: dict[str, Any],
    envs: ContainerEnvsDict,
    labels: ContainerLabelsDict,
) -> DockerContainerConfig:
    nano_cpus_limit = int(task_max_resources.get("CPU", 1) * 1e9)
    memory_limit = ByteSize(task_max_resources.get("RAM", 1024**3))
    env_variables = [
        "INPUT_FOLDER=/inputs",
        "OUTPUT_FOLDER=/outputs",
        "LOG_FOLDER=/logs",
        f"SC_COMP_SERVICES_SCHEDULED_AS={boot_mode.value}",
        f"SIMCORE_NANO_CPUS_LIMIT={nano_cpus_limit}",
        f"SIMCORE_MEMORY_BYTES_LIMIT={memory_limit}",
    ]
    if envs:
        env_variables += [f"{env_key}={env_value}" for env_key, env_value in envs.items()]
    config = DockerContainerConfig(
        Env=env_variables,
        Cmd=command,
        Image=f"{docker_registry}/{image}:{tag}",
        Labels=cast(dict[str, str], labels),
        HostConfig=ContainerHostConfig(
            Init=True,
            Binds=[
                f"{comp_volume_mount_point}/inputs:/inputs",
                f"{comp_volume_mount_point}/outputs:/outputs",
                f"{comp_volume_mount_point}/logs:/logs",
            ],
            Memory=memory_limit,
            NanoCPUs=nano_cpus_limit,
            MemorySwap=memory_limit,
        ),
    )
    _logger.debug(
        "Container configuration:\n%s\nenv_keys=%d",
        pformat(config.model_dump(exclude={"env"})),
        len(envs),
    )
    return config


@contextlib.asynccontextmanager
async def managed_container(
    docker_client: Docker, config: DockerContainerConfig, *, name: str | None = None
) -> AsyncIterator[DockerContainer]:
    container = None
    try:
        with log_context(_logger, logging.DEBUG, msg=f"managing container {name} for {config.image}"):
            container = await docker_client.containers.create(config.model_dump(by_alias=True), name=name)
            yield container
    except asyncio.CancelledError:
        if container:
            _logger.warning("Cancelling run of container %s, for %s", container.id, config.image)
        raise
    finally:
        try:
            if container:
                with log_context(
                    _logger,
                    logging.DEBUG,
                    msg=f"Removing container {name}:{container.id} for {config.image}",
                ):
                    await container.delete(v=True, force=True)
            _logger.info("Completed run of %s", config.image)
        except DockerError:
            _logger.exception(
                "Unknown error with docker client when removing container '%s'",
                container or name,
            )
            raise


def _guess_progress_value(progress_match: re.Match[str]) -> float:
    # can be anything from "23 percent", 23%, 23/234, 0.0-1.0
    value_str = progress_match.group("value")
    if progress_match.group("percent_sign"):
        # this is of the 23% kind
        return float(value_str.split("%")[0].strip()) / 100.0
    if progress_match.group("percent_explicit"):
        # this is of the 23 percent kind
        return float(value_str.split("percent")[0].strip()) / 100.0
    if progress_match.group("fraction"):
        # this is of the 23/123 kind
        nums = progress_match.group("fraction").strip().split("/")
        return float(nums[0].strip()) / float(nums[1].strip())
    # this is of the 0.0-1.0 kind
    return float(value_str.strip())


_OSPARC_LOG_NUM_PARTS: Final[int] = 2


async def _try_parse_progress(line: str, *, progress_regexp: re.Pattern[str]) -> float | None:
    with log_catch(_logger, reraise=False):
        # pattern might be like "timestamp log"
        log = line.strip("\n")
        split_log = log.split(" ", maxsplit=1)
        with contextlib.suppress(arrow.ParserError, ValueError):
            if len(split_log) == _OSPARC_LOG_NUM_PARTS and arrow.get(split_log[0]):
                log = split_log[1]
        if match := re.search(progress_regexp, log):
            return _guess_progress_value(match)

    return None


async def _parse_and_publish_logs(
    log_line: str,
    *,
    task_publishers: TaskPublisher,
    progress_regexp: re.Pattern[str],
    progress_bar: ProgressBarData,
) -> None:
    progress_value = await _try_parse_progress(log_line, progress_regexp=progress_regexp)
    if progress_value is not None:
        await progress_bar.set_(round(progress_value * 100.0))

    await task_publishers.publish_logs(message=log_line, log_level=guess_message_log_level(log_line))


async def _parse_container_log_file(  # noqa: PLR0913 # pylint: disable=too-many-arguments
    *,
    container: DockerContainer,
    progress_regexp: re.Pattern[str],
    service_key: ContainerImage,
    service_version: ContainerTag,
    container_name: str,
    task_publishers: TaskPublisher,
    task_volumes: TaskSharedVolumes,
    log_file_url: LogFileUploadURL,
    log_publishing_cb: LogPublishingCB,
    s3_settings: S3Settings | None,
    progress_bar: ProgressBarData,
    encryption: TransferEncryptionSettings | None,
) -> None:
    log_file = task_volumes.logs_folder / LEGACY_SERVICE_LOG_FILE_NAME
    with log_context(
        _logger,
        logging.DEBUG,
        "started monitoring of pre-1.0 service - using log file in /logs folder",
    ):
        try:
            async with aiofiles.open(log_file) as file_pointer:
                while (await container.show())["State"]["Running"]:
                    if line := await file_pointer.readline():
                        _logger.info(
                            "[%s]: %s",
                            f"{service_key}:{service_version} - {container.id}{container_name}",
                            line,
                        )
                        await _parse_and_publish_logs(
                            line,
                            task_publishers=task_publishers,
                            progress_regexp=progress_regexp,
                            progress_bar=progress_bar,
                        )

                # finish reading the logs if possible
                async for line in file_pointer:
                    _logger.info(
                        "[%s]: %s",
                        f"{service_key}:{service_version} - {container.id}{container_name}",
                        line,
                    )
                    await _parse_and_publish_logs(
                        line,
                        task_publishers=task_publishers,
                        progress_regexp=progress_regexp,
                        progress_bar=progress_bar,
                    )
        finally:
            # copy the log file to the log_file_url
            if log_file.exists():
                await push_file_to_remote(
                    log_file,
                    log_file_url,
                    log_publishing_cb=log_publishing_cb,
                    s3_settings=s3_settings,
                    encryption=encryption,
                )


async def _parse_container_docker_logs(  # noqa: PLR0913 # pylint: disable=too-many-arguments
    *,
    container: DockerContainer,
    progress_regexp: re.Pattern[str],
    service_key: ContainerImage,
    service_version: ContainerTag,
    container_name: str,
    task_publishers: TaskPublisher,
    log_file_url: LogFileUploadURL,
    log_publishing_cb: LogPublishingCB,
    s3_settings: S3Settings | None,
    progress_bar: ProgressBarData,
    encryption: TransferEncryptionSettings | None,
) -> None:
    """

    Raises:
        ServiceTimeoutLoggingError: raised when no logs are received for longer than _AIODOCKER_LOGS_TIMEOUT_S
    """
    app_settings = ApplicationSettings.create_from_envs()

    with log_context(
        _logger,
        logging.DEBUG,
        "started monitoring of >=1.0 service - using docker logs",
    ):
        async with aiofiles.tempfile.TemporaryDirectory() as tmp_dir:
            log_file_path = Path(tmp_dir) / f"{service_key.split(sep='/')[-1]}_{service_version}.logs"
            try:
                assert isinstance(container.docker.connector, aiohttp.UnixConnector)  # nosec
                async with Docker(
                    session=aiohttp.ClientSession(
                        connector=aiohttp.UnixConnector(container.docker.connector.path),
                        timeout=aiohttp.ClientTimeout(
                            total=None,  # NOTE: no timeout there as the job can run for a very long time
                        ),
                    )
                ) as docker_client_for_logs:
                    # NOTE: this is a workaround for aiodocker not being able to get the container
                    # logs when the container is not running
                    container_for_long_running_logs = await docker_client_for_logs.containers.get(container.id)
                    await container.show()
                    await container_for_long_running_logs.show()

                    log_file_path.parent.mkdir(parents=True, exist_ok=True)
                    async with aiofiles.open(log_file_path, mode="wb+") as log_fp:
                        raw_log_iterator = container_for_long_running_logs.log(
                            stdout=True,
                            stderr=True,
                            follow=True,
                            timestamps=True,
                        )

                        async for log_line in iter_with_timeout(
                            raw_log_iterator,
                            per_iteration_timeout=app_settings.DASK_SIDECAR_MAX_LOG_SILENCE_TIMEOUT,
                        ):
                            log_msg_without_timestamp = log_line.split(" ", maxsplit=1)[1]
                            _logger.info(
                                "[%s]: %s",
                                f"{service_key}:{service_version} - "
                                f"{container_for_long_running_logs.id}{container_name}",
                                log_msg_without_timestamp,
                            )
                            await log_fp.write(log_line.encode("utf-8"))
                            # NOTE: here we remove the timestamp, only needed for the file
                            await _parse_and_publish_logs(
                                log_msg_without_timestamp,
                                task_publishers=task_publishers,
                                progress_regexp=progress_regexp,
                                progress_bar=progress_bar,
                            )

            except TimeoutError as exc:
                await task_publishers.publish_logs(
                    message=f"Service {service_key}:{service_version} was silent (no logs) for more than "
                    f"{app_settings.DASK_SIDECAR_MAX_LOG_SILENCE_TIMEOUT}! Service will be aborted now.",
                    log_level=logging.ERROR,
                )
                raise ServiceTimeoutLoggingError(
                    service_key=service_key,
                    service_version=service_version,
                    container_id=container.id,
                    timeout_timedelta=app_settings.DASK_SIDECAR_MAX_LOG_SILENCE_TIMEOUT,
                ) from exc
            finally:
                with log_context(_logger, logging.INFO, "uploading docker logs file"):
                    # copy the log file to the log_file_url
                    await push_file_to_remote(
                        log_file_path,
                        log_file_url,
                        log_publishing_cb=log_publishing_cb,
                        s3_settings=s3_settings,
                        encryption=encryption,
                    )


async def _monitor_container_logs(  # noqa: PLR0913 # pylint: disable=too-many-arguments
    *,
    container: DockerContainer,
    progress_regexp: re.Pattern[str],
    service_key: ContainerImage,
    service_version: ContainerTag,
    task_publishers: TaskPublisher,
    integration_version: version.Version,
    task_volumes: TaskSharedVolumes,
    log_file_url: LogFileUploadURL,
    log_publishing_cb: LogPublishingCB,
    s3_settings: S3Settings | None,
    progress_bar: ProgressBarData,
    encryption: TransferEncryptionSettings | None,
) -> None:
    """Services running with integration version 0.0.0 are logging into a file
    that must be available in task_volumes.log / log.dat
    Services above are not creating a file and use the usual docker logging. These logs
    are retrieved using the usual cli 'docker logs CONTAINERID'

    Raises: ServiceTimeoutLoggingError if no logs are received for longer than _AIODOCKER_LOGS_TIMEOUT_S
            any error
    """

    container_info = await container.show()
    container_name = container_info.get("Name", "undefined")
    with log_context(
        _logger,
        logging.INFO,
        f"parse logs of {service_key}:{service_version} - {container.id}-{container_name}",
    ):
        if integration_version > LEGACY_INTEGRATION_VERSION:
            await _parse_container_docker_logs(
                container=container,
                progress_regexp=progress_regexp,
                service_key=service_key,
                service_version=service_version,
                container_name=container_name,
                task_publishers=task_publishers,
                log_file_url=log_file_url,
                log_publishing_cb=log_publishing_cb,
                s3_settings=s3_settings,
                progress_bar=progress_bar,
                encryption=encryption,
            )
        else:
            await _parse_container_log_file(
                container=container,
                progress_regexp=progress_regexp,
                service_key=service_key,
                service_version=service_version,
                container_name=container_name,
                task_publishers=task_publishers,
                task_volumes=task_volumes,
                log_file_url=log_file_url,
                log_publishing_cb=log_publishing_cb,
                s3_settings=s3_settings,
                progress_bar=progress_bar,
                encryption=encryption,
            )


def cancel_parent_on_child_exception[**P, T](func: Callable[P, T]) -> Callable[P, T]:
    """Decorator that cancels the parent task if the decorated function raises an exception.

    Replicates TaskGroup behavior without serialization issues for dask workers.
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        parent_task = asyncio.current_task()
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            # Cancel parent task when child task fails (same as TaskGroup behavior)
            if parent_task and not parent_task.done():
                parent_task.cancel("child task raised an exception, cancelling parent task")
            raise exc from None

    return wrapper


@contextlib.asynccontextmanager
async def managed_monitor_container_log_task(  # noqa: PLR0913, PLR0917 # pylint: disable=too-many-arguments
    container: DockerContainer,
    progress_regexp: re.Pattern[str],
    service_key: ContainerImage,
    service_version: ContainerTag,
    task_publishers: TaskPublisher,
    integration_version: version.Version,
    task_volumes: TaskSharedVolumes,
    log_file_url: LogFileUploadURL,
    log_publishing_cb: LogPublishingCB,
    s3_settings: S3Settings | None,
    progress_bar: ProgressBarData,
    encryption: TransferEncryptionSettings | None,
) -> AsyncIterator[Awaitable[None]]:
    """
    Raises:
        ServiceTimeoutLoggingError -- raised when no logs are received for longer than _AIODOCKER_LOGS_TIMEOUT_S
    """
    monitoring_task = None

    if integration_version == LEGACY_INTEGRATION_VERSION:
        # NOTE: ensure the file is present before the container is started (necessary for old services)
        log_file = task_volumes.logs_folder / LEGACY_SERVICE_LOG_FILE_NAME
        log_file.touch()
    try:

        @cancel_parent_on_child_exception
        async def _monitor_with_parent_cancellation() -> None:
            await _monitor_container_logs(
                container=container,
                progress_regexp=progress_regexp,
                service_key=service_key,
                service_version=service_version,
                task_publishers=task_publishers,
                integration_version=integration_version,
                task_volumes=task_volumes,
                log_file_url=log_file_url,
                log_publishing_cb=log_publishing_cb,
                s3_settings=s3_settings,
                progress_bar=progress_bar,
                encryption=encryption,
            )

        monitoring_task = asyncio.create_task(
            _monitor_with_parent_cancellation(),
            name=f"{service_key}:{service_version}_{container.id}_monitoring_task",
        )

        yield monitoring_task
        # wait for task to complete, so we get the complete log
        await monitoring_task
    except asyncio.CancelledError:
        if monitoring_task and not monitoring_task.done():
            await cancel_wait_task(monitoring_task)
        raise


_AIODOCKER_PULLING_TIMEOUT: Final[datetime.timedelta] = datetime.timedelta(hours=1)


async def pull_image(
    docker_client: Docker,
    docker_auth: DockerBasicAuth,
    service_key: ContainerImage,
    service_version: ContainerTag,
    log_publishing_cb: LogPublishingCB,
) -> None:
    async for pull_progress in docker_client.images.pull(
        f"{docker_auth.server_address}/{service_key}:{service_version}",
        stream=True,
        auth={
            "username": docker_auth.username,
            "password": docker_auth.password.get_secret_value(),
        },
        timeout=_AIODOCKER_PULLING_TIMEOUT.total_seconds(),
    ):
        await log_publishing_cb(
            f"Pulling {service_key}:{service_version}: {pull_progress}...",
            logging.DEBUG,
        )
    await log_publishing_cb(
        f"Docker image for {service_key}:{service_version} ready  on {socket.gethostname()}.",
        logging.INFO,
    )


async def get_image_labels(
    docker_client: Docker,
    docker_auth: DockerBasicAuth,
    service_key: ContainerImage,
    service_version: ContainerTag,
) -> ImageLabels:
    image_cfg = await docker_client.images.inspect(f"{docker_auth.server_address}/{service_key}:{service_version}")
    # NOTE: old services did not have the integration-version label
    # image labels are set to None when empty
    if image_labels := image_cfg["Config"].get("Labels"):
        _logger.debug("found following image labels:\n%s", pformat(image_labels))
        data = from_labels(image_labels, prefix_key=OSPARC_LABEL_PREFIXES[0], trim_key_head=False)
        return TypeAdapter(ImageLabels).validate_python(data)
    return ImageLabels()


async def get_computational_shared_data_mount_point(docker_client: Docker) -> Path:
    app_settings = ApplicationSettings.create_from_envs()
    try:
        _logger.debug(
            "getting computational shared data mount point for %s",
            app_settings.SIDECAR_COMP_SERVICES_SHARED_VOLUME_NAME,
        )
        volume_attributes = await DockerVolume(
            docker_client, app_settings.SIDECAR_COMP_SERVICES_SHARED_VOLUME_NAME
        ).show()
        _logger.debug("found following volume attributes: %s", pformat(volume_attributes))
        return Path(volume_attributes["Mountpoint"])

    except DockerError:
        _logger.exception(
            "Error while retrieving docker volume %s, returnining default %s instead",
            app_settings.SIDECAR_COMP_SERVICES_SHARED_VOLUME_NAME,
            app_settings.SIDECAR_COMP_SERVICES_SHARED_FOLDER,
        )
        return cast(Path, app_settings.SIDECAR_COMP_SERVICES_SHARED_FOLDER)
