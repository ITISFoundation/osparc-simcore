"""Upload certification state for output port content."""

import logging
from dataclasses import dataclass, field
from typing import Final

from models_library.services_types import ServicePortKey

from ._content_interface import Fingerprint
from ._content_monitor import PortContentMonitor

_logger: Final[logging.Logger] = logging.getLogger(__name__)


@dataclass(slots=True, kw_only=True)
class PortUploadTrust:
    """Tracks, for one port, the fingerprint a successful upload certified as stored.

    Certified means: the bytes behind that fingerprint are known to be in the remote store,
    because an upload of exactly that content finished without error in this session.
    """

    port_key: ServicePortKey
    monitor: PortContentMonitor

    _upload_candidate: Fingerprint | None = field(default=None, init=False)
    _uploaded_fingerprint: Fingerprint | None = field(default=None, init=False)
    _stored_content: bool = field(default=False, init=False)

    def is_certified(self, fingerprint: Fingerprint | None) -> bool:
        """True when a completed upload certified exactly this content"""
        return fingerprint is not None and self._uploaded_fingerprint == fingerprint

    def note_upload_started(self, fingerprint: Fingerprint) -> None:
        """Records the fingerprint the PUT is about to send and voids the previous certification"""
        self._upload_candidate = fingerprint
        self._uploaded_fingerprint = None  # only a verified unchanged upload certifies again
        self._stored_content = True  # a PUT may store bytes even if it later fails

    def note_upload_uncertified(self) -> None:
        """Clears the certification of an unidentified PUT: its content stays eligible"""
        self._upload_candidate = None
        self._uploaded_fingerprint = None
        self._stored_content = True  # a PUT may store bytes even when no scan identified them

    def has_stored_content(self) -> bool:
        """True once a PUT for this port started in this process; survives certification invalidation"""
        return self._stored_content

    async def verify_upload_completed(self) -> bool:
        """Rescans after a successful PUT; records the content as certified unless it changed"""
        fingerprint = await self.monitor.rescan()
        unchanged = fingerprint is not None and fingerprint == self._upload_candidate
        if unchanged:
            self._uploaded_fingerprint = fingerprint
        return unchanged
