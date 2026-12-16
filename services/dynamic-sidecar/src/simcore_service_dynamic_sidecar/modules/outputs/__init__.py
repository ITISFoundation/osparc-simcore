import asyncio
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi_lifespan_manager import LifespanManager

from ...core.settings import ApplicationSettings
from ...models.shared_store import get_shared_store
from ...modules.mounted_fs import MountedVolumes
from ._mirror_models import PortUnstableError
from ._mirror_store import SharedStoreMirrorStateStore
from ._mirror_watcher import OutputsMirrorWatcher
from ._outputs_mirror import OutputsMirror
from ._signature import PortDirectoryMissingError
from ._uploader import create_file_port_uploader, create_non_file_ports_uploader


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
    "OutputsMirror",
    "PortDirectoryMissingError",
    "PortUnstableError",
    "configure_outputs_mirror",
    "create_non_file_ports_uploader",
    "get_outputs_mirror",
)
