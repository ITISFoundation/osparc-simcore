"""Factory building the mirror's PortUploader from the app's collaborators"""

import logging
from asyncio import Lock
from functools import partial
from pathlib import Path
from typing import Final

from fastapi import FastAPI
from models_library.rabbitmq_messages import ProgressType
from servicelib.progress_bar import ProgressBarData
from simcore_sdk.node_ports_common.file_io_utils import LogRedirectCB

from ...core.rabbitmq import post_log_message, post_progress_message
from ...core.settings import ApplicationSettings
from ...modules.mounted_fs import MountedVolumes
from ...modules.nodeports import upload_file_port
from ...modules.notifications._notifications_ports import PortNotifier
from ._mirror_models import PortUploader

_logger: Final[logging.Logger] = logging.getLogger(__name__)


def create_file_port_uploader(app: FastAPI, commit_lock: Lock) -> PortUploader:
    """Build the callable that uploads one file output port for the mirror"""
    settings: ApplicationSettings = app.state.settings
    mounted_volumes: MountedVolumes = app.state.mounted_volumes
    outputs_path: Path = mounted_volumes.disk_outputs_path

    io_log_redirect_cb: LogRedirectCB | None = None
    if settings.RABBIT_SETTINGS:
        io_log_redirect_cb = partial(post_log_message, app, log_level=logging.INFO)

    port_notifier = PortNotifier(
        app,
        settings.DY_SIDECAR_USER_ID,
        settings.DY_SIDECAR_PROJECT_ID,
        settings.DY_SIDECAR_NODE_ID,
    )
    progress_cb = partial(post_progress_message, app, ProgressType.SERVICE_OUTPUTS_PUSHING)

    async def _upload_file_port(port_key: str) -> None:
        async with ProgressBarData(
            num_steps=1,
            progress_report_cb=progress_cb,
            description="uploading output port",
        ) as progress_bar:
            await upload_file_port(
                outputs_path,
                port_key,
                commit_lock=commit_lock,
                io_log_redirect_cb=io_log_redirect_cb,
                progress_bar=progress_bar,
                port_notifier=port_notifier,
            )

    return _upload_file_port
