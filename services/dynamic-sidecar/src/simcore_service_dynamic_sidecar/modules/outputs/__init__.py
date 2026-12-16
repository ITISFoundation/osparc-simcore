import asyncio
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi_lifespan_manager import LifespanManager

from ...core.settings import ApplicationSettings
from ...models.shared_store import get_shared_store
from ...modules.mounted_fs import MountedVolumes
from ._context import OutputsContext, configure_outputs_context
from ._manager import OutputsManager, configure_outputs_manager
from ._mirror_store import SharedStoreMirrorStateStore
from ._mirror_watcher import OutputsMirrorWatcher
from ._outputs_mirror import OutputsMirror
from ._uploader import create_file_port_uploader, create_non_file_ports_uploader
from ._watcher import (
    configure_outputs_watcher,
    disable_event_propagation,
    enable_event_propagation,
    event_propagation_disabled,
)


def configure_outputs(app_lifespan: LifespanManager[FastAPI]) -> None:
    configure_outputs_context(app_lifespan)
    configure_outputs_manager(app_lifespan)
    configure_outputs_watcher(app_lifespan)


async def _outputs_mirror_lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: ApplicationSettings = app.state.settings
    mounted_volumes: MountedVolumes = app.state.mounted_volumes

    # one commit lock for the whole sidecar, shared by every port upload
    commit_lock = asyncio.Lock()
    store = SharedStoreMirrorStateStore(get_shared_store(app))
    uploader = create_file_port_uploader(app, commit_lock)
    mirror = OutputsMirror(
        mounted_volumes.disk_outputs_path,
        uploader,
        store,
        settings.OUTPUTS_MIRROR_SETTINGS,
    )
    app.state.outputs_mirror = mirror

    watcher = OutputsMirrorWatcher(outputs_path=mounted_volumes.disk_outputs_path, mirror=mirror)
    try:
        await mirror.start()
        watcher.start()
    except Exception, asyncio.CancelledError:
        # everything that got started must be stopped again
        watcher.stop()
        await mirror.shutdown()
        raise

    try:
        yield
    finally:
        watcher.stop()
        await mirror.shutdown()


def configure_outputs_mirror(app_lifespan: LifespanManager[FastAPI]) -> None:
    app_lifespan.add(_outputs_mirror_lifespan)


def get_outputs_mirror(app: FastAPI) -> OutputsMirror:
    outputs_mirror: OutputsMirror = app.state.outputs_mirror
    return outputs_mirror


__all__: tuple[str, ...] = (
    "OutputsContext",
    "OutputsManager",
    "OutputsMirror",
    "configure_outputs",
    "configure_outputs_mirror",
    "create_non_file_ports_uploader",
    "disable_event_propagation",
    "enable_event_propagation",
    "event_propagation_disabled",
    "get_outputs_mirror",
)
