"""State, collaborators and errors of the outputs mirror"""

from dataclasses import dataclass, field
from typing import Protocol

from common_library.errors_classes import OsparcErrorMixin


@dataclass(slots=True)
class MirrorState:
    """Persisted state of the mirror: what is enabled, what the remote holds and which ports must be uploaded again"""

    enabled: bool = False
    file_port_keys: list[str] = field(default_factory=list)
    non_file_port_keys: list[str] = field(default_factory=list)
    signatures: dict[str, str] = field(default_factory=dict)
    repair_required_port_keys: list[str] = field(default_factory=list)


class PortUploader(Protocol):
    """Transfers one port directory to the remote, reading it from disk on its own;
    an empty port directory clears the remote copy
    """

    async def __call__(self, port_key: str) -> None: ...


class MirrorStateStore(Protocol):
    """Persistence adapter for MirrorState"""

    async def load(self) -> MirrorState: ...

    async def save(self, state: MirrorState) -> None: ...


class PortUnstableError(OsparcErrorMixin, RuntimeError):
    code: str = "dynamic_sidecar.outputs_mirror.port_unstable"  # type: ignore[assignment]
    msg_template: str = "Output port {port_key} content changed while being scanned"

    port_key: str


class UploadPortsFailedError(OsparcErrorMixin, RuntimeError):
    code: str = "dynamic_sidecar.outputs_mirror.upload_ports_failed"  # type: ignore[assignment]
    msg_template: str = "Failed uploading output ports: failed_port_keys={failed_port_keys}"

    failed_port_keys: list[str]
