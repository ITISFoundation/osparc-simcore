import asyncio
import logging
import signal
import threading
from pprint import pformat

import distributed
from aws_library.kms import SimcoreKMSAPI
from dask_task_models_library.container_tasks.docker import DockerBasicAuth
from dask_task_models_library.container_tasks.encryption import JobEncryptionContext
from dask_task_models_library.container_tasks.io import TaskOutputData
from dask_task_models_library.container_tasks.protocol import (
    ContainerTaskParameters,
    LogFileUploadURL,
)
from dask_task_models_library.plugins.task_life_cycle_worker_plugin import (
    TaskLifecycleWorkerPlugin,
)
from servicelib.logging_utils import log_context
from settings_library.s3 import S3Settings

from ._meta import print_dask_sidecar_banner
from .computational_sidecar.core import ComputationalSidecar
from .errors import EncryptionNotConfiguredError
from .rabbitmq_worker_plugin import RabbitMQPlugin
from .settings import ApplicationSettings
from .utils.dask import (
    TaskPublisher,
    get_current_task_resources,
    monitor_task_abortion,
    sanitize_exceptions_across_dask_boundary,
)
from .utils.encryption import ResolvedJobEncryptionContext, resolve_job_encryption_context
from .utils.logs import setup_app_logging

_logger = logging.getLogger(__name__)


class GracefulKiller:
    """this ensure the dask-worker is gracefully stopped.
    the current implementation of distributed.dask_workers does not call close() on the
    worker as it probably should. Note: this is still a work in progress though.
    """

    kill_now = False
    worker = None
    task = None

    def __init__(self, worker: distributed.Worker):
        signal.signal(signal.SIGINT, self.exit_gracefully)
        signal.signal(signal.SIGTERM, self.exit_gracefully)
        self.worker = worker

    def exit_gracefully(self, *_args):
        tasks = asyncio.all_tasks()
        _logger.warning(
            "Application shutdown detected!\n %s",
            pformat([t.get_name() for t in tasks]),
        )
        self.kill_now = True
        assert self.worker  # nosec
        self.task = asyncio.create_task(self.worker.close(timeout=5), name="close_dask_worker_task")


async def dask_setup(worker: distributed.Worker) -> None:
    """This is a special function recognized by dask when starting with flag --preload"""
    settings = ApplicationSettings.create_from_envs()
    setup_app_logging(settings)

    with log_context(_logger, logging.INFO, "Launch dask worker"):
        _logger.info("app settings: %s", settings.model_dump_json(indent=1))

        if threading.current_thread() is threading.main_thread():
            GracefulKiller(worker)

            loop = asyncio.get_event_loop()
            _logger.info("We do have a running loop in the main thread: %s", f"{loop=}")

        if settings.DASK_SIDECAR_RABBITMQ:
            try:
                await worker.plugin_add(RabbitMQPlugin(settings.DASK_SIDECAR_RABBITMQ), catch_errors=False)
            except Exception:
                await worker.close(reason="failed to add RabbitMQ plugin")
                raise
        try:
            await worker.plugin_add(TaskLifecycleWorkerPlugin(), catch_errors=False)
        except Exception:
            await worker.close(reason="failed to add TaskLifecycleWorkerPlugin")
            raise

        print_dask_sidecar_banner()


async def dask_teardown(worker: distributed.Worker) -> None:
    with log_context(_logger, logging.INFO, f"tear down dask worker at {worker.address}"):
        ...


async def _resolve_encryption(
    encryption: JobEncryptionContext | None,
    task_parameters: ContainerTaskParameters,
) -> ResolvedJobEncryptionContext | None:
    """Decrypts the job's KMS-wrapped root key, if any, right before it is needed.

    NOTE: this is the ONLY place in the whole platform where the root key is ever turned into
    plaintext - it must stay inside this (ephemeral, per-task) dask-sidecar worker process.
    """
    if encryption is None:
        return None

    settings = ApplicationSettings.create_from_envs()
    if settings.DASK_SIDECAR_KMS is None:
        msg = "job requires decryption but DASK_SIDECAR_KMS is not configured"
        raise EncryptionNotConfiguredError(msg=msg)

    kms_client = await SimcoreKMSAPI.create(settings.DASK_SIDECAR_KMS)
    try:
        return await resolve_job_encryption_context(
            encryption,
            kms_client,
            encryption_context={"project_id": f"{task_parameters.task_owner.project_id}"},
        )
    finally:
        await kms_client.close()


@sanitize_exceptions_across_dask_boundary
async def _run_computational_sidecar_async(
    *,
    task_parameters: ContainerTaskParameters,
    docker_auth: DockerBasicAuth,
    log_file_url: LogFileUploadURL,
    s3_settings: S3Settings | None,
    encryption: JobEncryptionContext | None,
) -> TaskOutputData:
    task_publishers = TaskPublisher(task_owner=task_parameters.task_owner)

    # NOTE: identity fields only: task_parameters carries substituted vendor/session
    # secrets in `envs` and presigned storage links in input/output data, and
    # log_file_url is a presigned upload link -- none may reach logs (INFO is default)
    owner = task_parameters.task_owner
    _logger.info(
        "run_computational_sidecar %s:%s on %s, owner=(user=%s project=%s node=%s), "
        "env_keys=%d, inputs=%d, outputs=%d, log_file=%s, s3_access=%s, encryption=%s",
        task_parameters.image,
        task_parameters.tag,
        task_parameters.boot_mode,
        owner.user_id,
        owner.project_id,
        owner.node_id,
        len(task_parameters.envs),
        len(task_parameters.input_data),
        len(task_parameters.output_data_keys),
        "yes" if log_file_url else "no",
        "yes" if s3_settings else "no",
        "enabled" if encryption else "disabled",
    )
    current_task = asyncio.current_task()
    assert current_task  # nosec
    async with monitor_task_abortion(task_name=current_task.get_name(), task_publishers=task_publishers):
        task_max_resources = get_current_task_resources()
        resolved_encryption = await _resolve_encryption(encryption, task_parameters)
        async with ComputationalSidecar(
            task_parameters=task_parameters,
            docker_auth=docker_auth,
            log_file_url=log_file_url,
            s3_settings=s3_settings,
            encryption=resolved_encryption,
            task_max_resources=task_max_resources,
            task_publishers=task_publishers,
        ) as sidecar:
            output_data = await sidecar.run(command=task_parameters.command)
        # same as above: output values carry presigned upload urls
        _logger.info("completed run of sidecar with output keys %s", sorted(output_data.keys()))
        return output_data


def run_computational_sidecar(
    task_parameters: ContainerTaskParameters,
    docker_auth: DockerBasicAuth,
    log_file_url: LogFileUploadURL,
    s3_settings: S3Settings | None,
    encryption: JobEncryptionContext | None = None,
) -> TaskOutputData:
    # NOTE: The event loop MUST BE created in the main thread prior to this
    # Dask creates threads to run these calls, and the loop shall be created before
    # else the loop might get closed by another thread running another task

    try:
        _ = asyncio.get_event_loop()
    except RuntimeError:
        # NOTE: this happens in testing when the dask cluster runs INProcess
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    return asyncio.get_event_loop().run_until_complete(
        _run_computational_sidecar_async(
            task_parameters=task_parameters,
            docker_auth=docker_auth,
            log_file_url=log_file_url,
            s3_settings=s3_settings,
            encryption=encryption,
        )
    )
