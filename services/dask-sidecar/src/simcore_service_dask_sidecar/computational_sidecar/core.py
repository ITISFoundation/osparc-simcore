import asyncio
import logging
import os
import socket
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from pprint import pformat
from types import TracebackType
from typing import Any, Final, Self, cast
from uuid import uuid4

from aiodocker import Docker
from common_library.json_serialization import json_dumps
from dask_task_models_library.container_tasks.docker import DockerBasicAuth
from dask_task_models_library.container_tasks.errors import (
    ServiceInputsUseFileToKeyMapButReceivesZipDataError,
    ServiceOutOfMemoryError,
    ServiceRuntimeError,
    ServiceTimeoutLoggingError,
)
from dask_task_models_library.container_tasks.io import FileUrl, TaskOutputData
from dask_task_models_library.container_tasks.protocol import ContainerTaskParameters
from models_library.progress_bar import ProgressReport
from packaging import version
from pydantic import ByteSize, TypeAdapter, ValidationError
from pydantic.networks import AnyUrl
from servicelib.logging_utils import LogLevelInt, LogMessageStr, log_catch
from servicelib.progress_bar import ProgressBarData
from settings_library.s3 import S3Settings
from yarl import URL

from ..settings import ApplicationSettings
from ..utils.dask import TaskPublisher
from ..utils.encryption import ResolvedJobEncryptionContext
from ..utils.files import (
    check_need_unzipping,
    pull_file_from_remote,
    push_file_to_remote,
)
from .docker_utils import (
    create_container_config,
    get_computational_shared_data_mount_point,
    get_image_labels,
    managed_container,
    managed_monitor_container_log_task,
    pull_image,
)
from .errors import ServiceBadFormattedOutputError
from .models import LEGACY_INTEGRATION_VERSION, ImageLabels
from .task_shared_volume import TaskSharedVolumes

_logger = logging.getLogger(__name__)
CONTAINER_WAIT_TIME_SECS = 2
_TASK_PROCESSING_PROGRESS_WEIGHT: Final[float] = 0.99
_OOM_EXIT_CODE: Final[int] = 137  # 128 + SIGKILL(9), e.g. sent by the kernel memory-cgroup OOM killer


def _is_oom_kill(container_state: dict[str, Any]) -> bool:
    """Detects that the container's main process died from an out-of-memory kill.

    Docker reports ``State.OOMKilled`` from the container memory-cgroup OOM event, but it
    can be missing (reported as False) even when the kernel OOM killer SIGKILLed the main
    process, in which case ``State.ExitCode`` is still 128 + SIGKILL = 137.
    """
    return bool(container_state.get("OOMKilled", False)) or container_state.get("ExitCode") == _OOM_EXIT_CODE


@dataclass(kw_only=True, frozen=True, slots=True)
class ComputationalSidecar:
    task_parameters: ContainerTaskParameters
    docker_auth: DockerBasicAuth
    log_file_url: AnyUrl
    task_max_resources: dict[str, float]
    task_publishers: TaskPublisher
    s3_settings: S3Settings | None
    encryption: ResolvedJobEncryptionContext | None

    def _create_file_download_task(
        self,
        input_key: str,
        input_params: FileUrl,
        task_volumes: TaskSharedVolumes,
    ) -> Coroutine:
        file_name = input_params.file_mapping or Path(URL(f"{input_params.url}").path.strip("/")).name
        destination_path = task_volumes.inputs_folder / file_name

        need_unzipping = check_need_unzipping(input_params.url, input_params.file_mime_type, destination_path)
        if input_params.file_mapping and need_unzipping:
            raise ServiceInputsUseFileToKeyMapButReceivesZipDataError(
                service_key=self.task_parameters.image,
                service_version=self.task_parameters.tag,
                input_key=input_key,
                file_to_key_map=input_params.file_mapping,
            )

        if destination_path.parent != task_volumes.inputs_folder:
            # NOTE: only 'task_volumes.inputs_folder' part of 'destination_path' is guaranteed,
            # if extra subfolders via file-mapping,
            # then we make them first
            destination_path.parent.mkdir(parents=True)

        return pull_file_from_remote(
            input_params.url,
            input_params.file_mime_type,
            destination_path,
            log_publishing_cb=self._publish_sidecar_log,
            s3_settings=self.s3_settings,
            encryption=(self.encryption.transfer_settings_for_input(input_key) if self.encryption else None),
        )

    async def _write_input_data(
        self,
        task_volumes: TaskSharedVolumes,
        integration_version: version.Version,
    ) -> None:
        input_data_file = (
            task_volumes.inputs_folder
            / f"{'inputs' if integration_version > LEGACY_INTEGRATION_VERSION else 'input'}.json"
        )
        local_input_data_file = {}
        download_tasks: list[tuple[str, Coroutine]] = []

        for input_key, input_params in self.task_parameters.input_data.items():
            if isinstance(input_params, FileUrl):
                download_tasks.append(
                    (input_key, self._create_file_download_task(input_key, input_params, task_volumes))
                )
            else:
                local_input_data_file[input_key] = input_params

        # NOTE: concurrent download cannot be done as download is done in a flat folder and might override files with same name
        for _, task in download_tasks:
            await task

        input_data_file.write_text(json_dumps(local_input_data_file))

        await self._publish_sidecar_log("All the input data were downloaded.")

    async def _retrieve_output_data(
        self,
        task_volumes: TaskSharedVolumes,
        integration_version: version.Version,
    ) -> TaskOutputData:
        try:
            await self._publish_sidecar_log("Retrieving output data...")
            _logger.debug(
                "following files are located in output folder %s:\n%s",
                task_volumes.outputs_folder,
                pformat(list(task_volumes.outputs_folder.rglob("*"))),
            )
            _logger.debug(
                "following outputs will be searched for: keys=%s",
                sorted(self.task_parameters.output_data_keys.keys()),
            )

            output_data = TaskOutputData.from_task_output(
                self.task_parameters.output_data_keys,
                task_volumes.outputs_folder,
                ("outputs.json" if integration_version > LEGACY_INTEGRATION_VERSION else "output.json"),
            )

            upload_tasks = []
            for output_key, output_params in output_data.items():
                if isinstance(output_params, FileUrl):
                    assert (  # nosec
                        output_params.file_mapping
                    ), f"{output_params.model_dump_json(indent=1)} expected resolved in TaskOutputData.from_task_output"

                    src_path = task_volumes.outputs_folder / output_params.file_mapping
                    upload_tasks.append(
                        push_file_to_remote(
                            src_path,
                            output_params.url,
                            log_publishing_cb=self._publish_sidecar_log,
                            s3_settings=self.s3_settings,
                            encryption=(
                                self.encryption.transfer_settings_for_output(output_key) if self.encryption else None
                            ),
                        )
                    )
            await asyncio.gather(*upload_tasks)

            await self._publish_sidecar_log("All the output data were uploaded.")
            # output_data carries the presigned upload urls from the schema: log
            # the output keys only
            _logger.info("retrieved outputs data: keys=%s", sorted(output_data.keys()))
            return output_data

        except (ValueError, ValidationError) as exc:
            raise ServiceBadFormattedOutputError(
                service_key=self.task_parameters.image,
                service_version=self.task_parameters.tag,
                exc=exc,
            ) from exc

    async def _publish_sidecar_log(self, log: LogMessageStr, log_level: LogLevelInt = logging.INFO) -> None:
        await self.task_publishers.publish_logs(message=f"[sidecar] {log}", log_level=log_level)

    async def run(self, command: list[str]) -> TaskOutputData:
        # ensure we pass the initial logs and progress
        await self._publish_sidecar_log(
            f"Starting task {self.task_parameters.image}:{self.task_parameters.tag} on {socket.gethostname()}..."
        )
        # NOTE: this is for tracing purpose
        _logger.info("Running task owner: %s", self.task_parameters.task_owner)
        _logger.info("encryption: %s", "enabled" if self.encryption else "disabled")

        settings = ApplicationSettings.create_from_envs()
        run_id = f"{uuid4()}"
        async with (
            Docker() as docker_client,
            TaskSharedVolumes(Path(f"{settings.SIDECAR_COMP_SERVICES_SHARED_FOLDER}/{run_id}")) as task_volumes,
            ProgressBarData(
                num_steps=3,
                step_weights=[5 / 100, 90 / 100, 5 / 100],
                progress_report_cb=self.task_publishers.publish_progress,
                description="running",
            ) as progress_bar,
        ):
            # PRE-PROCESSING
            await pull_image(
                docker_client,
                self.docker_auth,
                self.task_parameters.image,
                self.task_parameters.tag,
                self._publish_sidecar_log,
            )

            image_labels: ImageLabels = await get_image_labels(
                docker_client,
                self.docker_auth,
                self.task_parameters.image,
                self.task_parameters.tag,
            )
            computational_shared_data_mount_point = await get_computational_shared_data_mount_point(docker_client)
            config = await create_container_config(
                docker_registry=self.docker_auth.server_address,
                image=self.task_parameters.image,
                tag=self.task_parameters.tag,
                command=command,
                comp_volume_mount_point=f"{computational_shared_data_mount_point}/{run_id}",
                boot_mode=self.task_parameters.boot_mode,
                task_max_resources=self.task_max_resources,
                envs=self.task_parameters.envs,
                labels=self.task_parameters.labels,
            )
            await self._write_input_data(task_volumes, image_labels.get_integration_version())
            await progress_bar.update()  # NOTE:  (1 step weighting 5%)
            # PROCESSING (1 step weighted 90%)
            async with (
                managed_container(
                    docker_client,
                    config,
                    name=f"{self.task_parameters.image.split(sep='/')[-1]}_{run_id}",
                ) as container,
                progress_bar.sub_progress(100, description="processing") as processing_progress_bar,
                managed_monitor_container_log_task(
                    container=container,
                    progress_regexp=image_labels.get_progress_regexp(),
                    service_key=self.task_parameters.image,
                    service_version=self.task_parameters.tag,
                    task_publishers=self.task_publishers,
                    integration_version=image_labels.get_integration_version(),
                    task_volumes=task_volumes,
                    log_file_url=self.log_file_url,
                    log_publishing_cb=self._publish_sidecar_log,
                    s3_settings=self.s3_settings,
                    progress_bar=processing_progress_bar,
                    encryption=(self.encryption.transfer_settings_for_logs() if self.encryption else None),
                ),
            ):
                await container.start()
                await self._publish_sidecar_log(
                    f"Service {self.task_parameters.image}:{self.task_parameters.tag} "
                    f"started as '{container.id}' on {socket.gethostname()}..."
                )
                # wait until the container finished, either success or fail or timeout
                while (container_data := await container.show())["State"]["Running"]:  # noqa: ASYNC110
                    await asyncio.sleep(CONTAINER_WAIT_TIME_SECS)

                async def _safe_get_last_logs() -> list[str]:
                    with log_catch(_logger, reraise=False):
                        last_logs = await cast(
                            Coroutine,
                            container.log(stdout=True, stderr=True, tail=20, follow=False),
                        )
                        assert isinstance(last_logs, list)  # nosec
                        return last_logs
                    return ["Unexpected error: Could not retrieve logs."]

                # Check for OOM kill (OOMKilled flag or SIGKILL exit code when the flag is missing)
                if _is_oom_kill(container_data["State"]):
                    raise ServiceOutOfMemoryError(
                        service_key=self.task_parameters.image,
                        service_version=self.task_parameters.tag,
                        service_resources=TypeAdapter(ByteSize)
                        .validate_python(self.task_max_resources.get("RAM", 0))
                        .human_readable(),
                        container_id=container.id,
                        service_logs=await _safe_get_last_logs(),
                    )

                if container_data["State"]["ExitCode"] > os.EX_OK:
                    raise ServiceRuntimeError(
                        service_key=self.task_parameters.image,
                        service_version=self.task_parameters.tag,
                        container_id=container.id,
                        exit_code=container_data["State"]["ExitCode"],
                        service_logs=await _safe_get_last_logs(),
                    )
                await self._publish_sidecar_log(
                    f"Service {self.task_parameters.image}:{self.task_parameters.tag} completed successfully."
                )

            # POST-PROCESSING (1 step weighted 5%)
            results = await self._retrieve_output_data(task_volumes, image_labels.get_integration_version())
            await self._publish_sidecar_log(
                f"Uploaded output data of {self.task_parameters.image}:{self.task_parameters.tag} successfully."
            )
            return results

    async def __aenter__(self) -> Self:
        # ensure we start publishing progress
        self.task_publishers.publish_progress(ProgressReport(actual_value=0))
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc:
            if isinstance(exc, asyncio.CancelledError):
                # cancelled errors are not logged as errors
                await self._publish_sidecar_log("Service was cancelled.")
            elif isinstance(exc, ServiceTimeoutLoggingError | ServiceOutOfMemoryError):
                await self._publish_sidecar_log(f"{exc}", log_level=logging.ERROR)
                await self._publish_sidecar_log(
                    "TIP: There might be more information in the service log to help debug the service issue.",
                )

            else:
                await self._publish_sidecar_log(f"Service error: {exc}", log_level=logging.ERROR)
                await self._publish_sidecar_log(
                    "TIP: There might be more information in the service log to help debug the service issue.",
                )
        # ensure we pass the final progress
        self.task_publishers.publish_progress(ProgressReport(actual_value=1))
