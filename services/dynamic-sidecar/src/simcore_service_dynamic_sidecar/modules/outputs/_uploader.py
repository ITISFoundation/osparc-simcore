"""Factories building the mirror upload callables from the app's collaborators"""

import logging
from asyncio import Lock
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Final

from fastapi import FastAPI
from models_library.rabbitmq_messages import ProgressType
from servicelib.progress_bar import AsyncReportCB, ProgressBarData
from simcore_sdk.node_ports_common.file_io_utils import LogRedirectCB

from ...core.rabbitmq import post_log_message, post_progress_message
from ...core.settings import ApplicationSettings
from ...modules.mounted_fs import MountedVolumes
from ...modules.nodeports import upload_file_port, upload_non_file_ports
from ...modules.notifications._notifications_ports import PortNotifier
from ._mirror_models import PortUploader

type NonFilePortsUploader = Callable[[list[str]], Awaitable[None]]

_logger: Final[logging.Logger] = logging.getLogger(__name__)


def _create_wiring(app: FastAPI) -> tuple[Path, LogRedirectCB | None, PortNotifier, AsyncReportCB]:
    settings: ApplicationSettings = app.state.settings
    mounted_volumes: MountedVolumes = app.state.mounted_volumes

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

    return mounted_volumes.disk_outputs_path, io_log_redirect_cb, port_notifier, progress_cb


def create_file_port_uploader(app: FastAPI, commit_lock: Lock) -> PortUploader:
    """Build the callable that uploads one file output port for the mirror"""
    outputs_path, io_log_redirect_cb, port_notifier, progress_cb = _create_wiring(app)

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


def create_non_file_ports_uploader(app: FastAPI) -> NonFilePortsUploader:
    """Build the callable that uploads the non-file output ports from key_values.json"""
    outputs_path, io_log_redirect_cb, port_notifier, progress_cb = _create_wiring(app)

    async def _upload_non_file_ports(port_keys: list[str]) -> None:
        async with ProgressBarData(
            num_steps=1,
            progress_report_cb=progress_cb,
            description="uploading non-file output ports",
        ) as progress_bar:
            await upload_non_file_ports(
                outputs_path,
                port_keys,
                io_log_redirect_cb=io_log_redirect_cb,
                progress_bar=progress_bar,
                port_notifier=port_notifier,
            )

    return _upload_non_file_ports
