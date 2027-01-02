"""Watcher handing the output port keys of filesystem events to the mirror loop"""

import asyncio
import logging
from pathlib import Path
from typing import Final

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from ._outputs_mirror import OutputsMirror

_logger: Final[logging.Logger] = logging.getLogger(__name__)

_WATCHER_THREAD_NAME: Final[str] = "outputs-mirror-watcher"


class _PortKeyEventHandler(FileSystemEventHandler):
    """Maps an event path to its port key: the first component under the outputs path

    Runs on the observer thread and only hands the key to the event loop; paths
    outside a first level directory of the outputs path have no port key and are
    dropped here, unknown port keys are dropped by the mirror.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, outputs_path: Path, mirror: OutputsMirror) -> None:
        self._loop = loop
        self._outputs_path = outputs_path
        self._mirror = mirror
        self._active: bool = True

    def deactivate(self) -> None:
        self._active = False

    def on_any_event(self, event: FileSystemEvent) -> None:
        if not self._active:
            return
        paths: list[str] = [str(event.src_path)]
        dest_path: str | None = getattr(event, "dest_path", None)
        if dest_path is not None:
            paths.append(str(dest_path))
        for path in paths:
            if (port_key := self._get_port_key(path, is_directory=event.is_directory)) is not None:
                self._deliver(port_key)

    def _get_port_key(self, path: str, *, is_directory: bool) -> str | None:
        try:
            relative = Path(path).relative_to(self._outputs_path)
        except ValueError:
            return None
        if not relative.parts:
            return None
        if len(relative.parts) == 1 and not is_directory:
            return None
        return relative.parts[0]

    def _deliver(self, port_key: str) -> None:
        try:
            self._loop.call_soon_threadsafe(self._mirror.notify_changed, port_key)
        except RuntimeError:
            # the loop is closing while the observer thread still delivers
            _logger.debug("Dropped event for output port %s, the event loop is closed", port_key)


class OutputsMirrorWatcher:
    """Watches the outputs directory recursively and delivers the changed port keys

    The watch covers port directories created later; lost events are covered
    by the mirror's periodic check.
    """

    def __init__(self, *, outputs_path: Path, mirror: OutputsMirror) -> None:
        self._outputs_path = outputs_path
        self._mirror = mirror
        self._observer: BaseObserver | None = None
        self._handler: _PortKeyEventHandler | None = None

    def start(self) -> None:
        handler = _PortKeyEventHandler(asyncio.get_running_loop(), self._outputs_path, self._mirror)
        observer = Observer()
        observer.name = _WATCHER_THREAD_NAME
        observer.schedule(handler, str(self._outputs_path), recursive=True)
        self._handler = handler
        self._observer = observer
        observer.start()

    def stop(self) -> None:
        if self._observer is None or self._handler is None:
            return
        self._handler.deactivate()
        self._observer.stop()
        self._observer.join()
        self._observer = None
