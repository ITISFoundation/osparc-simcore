"""Pins the k8s pause backend to freezing and thawing the pod container in the kind node.

A test that believes a broker is paused must never run against a running one, so the helper has
to verify the freeze instead of trusting the `ctr` exit code, and it has to thaw even when the
test body raises.
"""

# pylint: disable=redefined-outer-name

import datetime
import re
import subprocess
from collections.abc import Callable, Sequence
from typing import Any
from unittest import mock

import pytest
from pytest_simcore.helpers.k8s_paused_container import paused_k8s_container

_CLUSTER_NAME: str = "simcore"
_THAWED_CGROUP_STATE: str = "frozen 0"
_FROZEN_CGROUP_STATE: str = "frozen 1"
_CONTAINER_ID: str = "1a2b3c4d"
_NODE: str = "simcore-control-plane"
_PAUSE_COMMAND: str = f"ctr -a /run/containerd/containerd.sock -n k8s.io tasks pause {_CONTAINER_ID}"
_RESUME_COMMAND: str = f"ctr -a /run/containerd/containerd.sock -n k8s.io tasks resume {_CONTAINER_ID}"


class _TestBodyError(RuntimeError):
    """Stands in for the paused test failing on its own"""


_TEST_BODY_ERROR_MESSAGE: str = "the test failed while the broker was paused"


class _FakeKindNode:
    """Stands in for the host docker CLI and the single node container of a kind cluster

    Answers the `docker ps` lookup of the node and, through `docker exec`, the crictl, ctr and
    cgroup queries run inside it, applying `ctr tasks pause|resume` to a frozen flag.
    """

    def __init__(
        self,
        container_ids: Sequence[str],
        *,
        accepts_pause: bool = True,
        applies_freeze: bool = True,
        reports_freeze_state: bool = True,
    ) -> None:
        self._container_ids = container_ids
        self._accepts_pause = accepts_pause
        self._applies_freeze = applies_freeze
        self._reports_freeze_state = reports_freeze_state
        self.ctr_commands: list[str] = []
        self.frozen = False

    def run(self, cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        match cmd:
            case ["docker", "ps", *args] if f"label=io.x-k8s.kind.cluster={_CLUSTER_NAME}" in args:
                stdout = _NODE
            case ["docker", "exec", node, "sh", "-c", script] if node == _NODE:
                stdout = self._run_in_node(cmd, script)
            case _:
                stdout = ""
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=stdout, stderr="")

    def _run_in_node(self, cmd: list[str], script: str) -> str:
        tool, *_ = script.split()
        if tool == "crictl" and " ps " in script:
            return "\n".join(self._container_ids)
        if tool == "crictl" and " inspect " in script:
            return "42"
        if tool == "cat" and "/cgroup.events" in script:
            if not self._reports_freeze_state:
                return "populated 1\n"
            return f"populated 1\n{_FROZEN_CGROUP_STATE if self.frozen else _THAWED_CGROUP_STATE}\n"
        if tool == "ctr":
            self.ctr_commands.append(script)
            if script == _PAUSE_COMMAND:
                if not self._accepts_pause:
                    raise subprocess.CalledProcessError(1, cmd, stderr="ctr: task must be running")
                self.frozen = self._applies_freeze
            elif script == _RESUME_COMMAND:
                self.frozen = False
        return ""


@pytest.fixture
def create_fake_kind_node(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _FakeKindNode]:
    def _create(container_ids: Sequence[str] = (_CONTAINER_ID,), **node_behaviour: bool) -> _FakeKindNode:
        node = _FakeKindNode(container_ids, **node_behaviour)
        monkeypatch.setattr(subprocess, "run", mock.create_autospec(subprocess.run, side_effect=node.run))
        return node

    return _create


async def test_the_container_is_frozen_for_the_block_and_thawed_after_it(
    create_fake_kind_node: Callable[..., _FakeKindNode],
):
    node = create_fake_kind_node()

    async with paused_k8s_container(_CLUSTER_NAME, "rabbit"):
        assert node.frozen
        assert node.ctr_commands == [_PAUSE_COMMAND]

    assert not node.frozen
    assert node.ctr_commands == [_PAUSE_COMMAND, _RESUME_COMMAND]


async def test_the_container_is_thawed_when_the_block_raises(create_fake_kind_node: Callable[..., _FakeKindNode]):
    node = create_fake_kind_node()

    with pytest.raises(_TestBodyError, match="failed while the broker was paused"):
        async with paused_k8s_container(_CLUSTER_NAME, "rabbit"):
            raise _TestBodyError(_TEST_BODY_ERROR_MESSAGE)

    assert not node.frozen
    assert node.ctr_commands == [_PAUSE_COMMAND, _RESUME_COMMAND]


async def test_a_freeze_that_does_not_take_effect_is_rejected(create_fake_kind_node: Callable[..., _FakeKindNode]):
    node = create_fake_kind_node(applies_freeze=False)

    with pytest.raises(AssertionError, match=re.escape(f"cgroup state is '{_THAWED_CGROUP_STATE}'")):
        async with paused_k8s_container(_CLUSTER_NAME, "rabbit", freeze_timeout=datetime.timedelta(milliseconds=100)):
            pytest.fail("the container was never frozen")

    assert node.ctr_commands == [_PAUSE_COMMAND, _RESUME_COMMAND]


async def test_a_rejected_pause_command_is_reported_without_resuming(
    create_fake_kind_node: Callable[..., _FakeKindNode],
):
    node = create_fake_kind_node(accepts_pause=False)

    with pytest.raises(RuntimeError, match="ctr: task must be running"):
        async with paused_k8s_container(_CLUSTER_NAME, "rabbit"):
            pytest.fail("the pause was rejected")

    assert node.ctr_commands == [_PAUSE_COMMAND]


async def test_a_node_that_reports_no_freeze_state_is_rejected(create_fake_kind_node: Callable[..., _FakeKindNode]):
    node = create_fake_kind_node(reports_freeze_state=False)

    with pytest.raises(RuntimeError, match="one 'frozen' line"):
        async with paused_k8s_container(_CLUSTER_NAME, "rabbit"):
            pytest.fail("the freeze state was never read")

    assert node.ctr_commands == [_PAUSE_COMMAND, _RESUME_COMMAND]


@pytest.mark.parametrize(
    "container_ids",
    [pytest.param([], id="none"), pytest.param([_CONTAINER_ID, "5e6f7a8b"], id="two")],
)
async def test_anything_but_one_container_of_that_name_is_rejected(
    create_fake_kind_node: Callable[..., _FakeKindNode], container_ids: list[str]
):
    node = create_fake_kind_node(container_ids)

    with pytest.raises(RuntimeError, match="exactly one running container named 'rabbit'"):
        async with paused_k8s_container(_CLUSTER_NAME, "rabbit"):
            pytest.fail("there is no single container to freeze")

    assert not node.ctr_commands
