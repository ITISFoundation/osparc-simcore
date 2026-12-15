"""Tests for pausing Kubernetes containers through the Docker API."""

# pylint: disable=redefined-outer-name

from collections.abc import Callable, Sequence
from functools import partial
from typing import Final
from unittest import mock

import aiodocker
import pytest
from aiodocker.containers import DockerContainer, DockerContainers
from aiodocker.execs import Exec
from aiodocker.stream import Message, Stream
from pytest_mock.plugin import MockerFixture
from pytest_simcore.helpers.k8s_paused_container import paused_k8s_container

_CONTAINER_ID: Final[str] = "1a2b3c4d"
_NODE_ID: Final[str] = "simcore-control-plane"
_PAUSE_COMMAND: Final[str] = f"ctr -a /run/containerd/containerd.sock -n k8s.io tasks pause {_CONTAINER_ID}"
_RESUME_COMMAND: Final[str] = f"ctr -a /run/containerd/containerd.sock -n k8s.io tasks resume {_CONTAINER_ID}"
_TEST_BODY_ERROR_MESSAGE: Final[str] = "the test failed while the broker was paused"


class _TestBodyError(RuntimeError):
    """Stands in for the paused test failing on its own."""


def _scripts_for_action(scripts: list[str], action: str) -> list[str]:
    return [script for script in scripts if f"tasks {action} " in script]


def _command_result(
    script: str,
    container_ids: Sequence[str],
    frozen: list[bool],
    *,
    accepts_pause: bool,
    applies_freeze: bool,
    reports_process_state: bool,
) -> tuple[str, int]:
    if " ps --state running " in script:
        return "\n".join(container_ids), 0
    if ".info.pid" in script:
        return "42", 0
    if script.startswith("cat /proc/"):
        if not reports_process_state:
            return "Name:\tbeam.smp\nTgid:\t42\n", 0
        state = "T (stopped)" if frozen[0] else "S (sleeping)"
        return f"Name:\tbeam.smp\nState:\t{state}\n", 0
    if script.endswith(f"tasks pause {_CONTAINER_ID}"):
        if not accepts_pause:
            return "ctr: task must be running", 1
        frozen[0] = applies_freeze
    elif script.endswith(f"tasks resume {_CONTAINER_ID}"):
        frozen[0] = False
    return "", 0


def _create_mock_kind_node(
    mocker: MockerFixture,
    container_ids: Sequence[str] = (_CONTAINER_ID,),
    *,
    accepts_pause: bool = True,
    applies_freeze: bool = True,
    reports_process_state: bool = True,
    node_ids: Sequence[str] = (_NODE_ID,),
) -> tuple[list[str], list[bool]]:
    scripts: list[str] = []
    frozen: list[bool] = [False]
    docker_client = mock.create_autospec(aiodocker.Docker, instance=True)
    docker_client.containers = mock.create_autospec(DockerContainers, instance=True)
    nodes = [DockerContainer(docker_client, id=node_id) for node_id in node_ids]
    docker_client.containers.list.return_value = nodes

    async def _execute(*, cmd: Sequence[str], **_kwargs: bool) -> Exec:
        script = cmd[2]
        scripts.append(script)
        output, exit_code = _command_result(
            script,
            container_ids,
            frozen,
            accepts_pause=accepts_pause,
            applies_freeze=applies_freeze,
            reports_process_state=reports_process_state,
        )
        stream_mock = mock.create_autospec(Stream, instance=True)
        stream_mock.configure_mock(
            **{
                "__aenter__.return_value": stream_mock,
                "__aexit__.return_value": None,
                "read_out.side_effect": [Message(1, output.encode()), None],
            },
        )
        exec_instance = mock.create_autospec(Exec, instance=True)
        exec_instance.configure_mock(
            **{"start.return_value": stream_mock, "inspect.return_value": {"ExitCode": exit_code}}
        )
        typed_exec_instance: Exec = exec_instance
        return typed_exec_instance

    for node in nodes:
        mocker.patch.object(node, "exec", autospec=True, side_effect=_execute)
    docker_context = mocker.patch(
        "pytest_simcore.helpers.k8s_paused_container.aiodocker.Docker",
        autospec=True,
        return_value=docker_client,
    )
    docker_context.return_value.__aenter__.return_value = docker_client
    docker_context.return_value.__aexit__.return_value = None
    return scripts, frozen


@pytest.fixture
def create_mock_kind_node(mocker: MockerFixture) -> Callable[..., tuple[list[str], list[bool]]]:
    return partial(_create_mock_kind_node, mocker)


async def test_the_container_is_frozen_for_the_block_and_thawed_after_it(create_mock_kind_node):
    scripts, frozen = create_mock_kind_node()

    async with paused_k8s_container("simcore", "rabbit"):
        assert frozen[0]
        assert _scripts_for_action(scripts, "pause") == [_PAUSE_COMMAND]

    assert not frozen[0]
    assert _scripts_for_action(scripts, "resume") == [_RESUME_COMMAND]


async def test_the_container_is_thawed_when_the_block_raises(create_mock_kind_node):
    scripts, frozen = create_mock_kind_node()

    with pytest.raises(_TestBodyError, match="the test failed"):
        async with paused_k8s_container("simcore", "rabbit"):
            raise _TestBodyError(_TEST_BODY_ERROR_MESSAGE)

    assert not frozen[0]
    assert _scripts_for_action(scripts, "resume") == [_RESUME_COMMAND]


async def test_a_rejected_pause_command_is_reported_without_resuming(create_mock_kind_node):
    scripts, frozen = create_mock_kind_node(accepts_pause=False)

    with pytest.raises(RuntimeError, match="ctr: task must be running"):
        async with paused_k8s_container("simcore", "rabbit"):
            pytest.fail("the pause was rejected")

    assert not frozen[0]
    assert _scripts_for_action(scripts, "resume") == []


async def test_a_freeze_that_does_not_take_effect_is_rejected(create_mock_kind_node, monkeypatch):
    scripts, frozen = create_mock_kind_node(applies_freeze=False)
    monkeypatch.setattr("pytest_simcore.helpers.k8s_paused_container._FREEZE_TIMEOUT_S", 0.1)

    with pytest.raises(AssertionError, match="state is 'S \\(sleeping\\)'"):
        async with paused_k8s_container("simcore", "rabbit"):
            pytest.fail("the container was never frozen")

    assert not frozen[0]
    assert _scripts_for_action(scripts, "resume") == []


async def test_a_node_that_reports_no_process_state_is_rejected(create_mock_kind_node):
    scripts, _ = create_mock_kind_node(reports_process_state=False)

    with pytest.raises(RuntimeError, match="one State line"):
        async with paused_k8s_container("simcore", "rabbit"):
            pytest.fail("the process state was never read")

    assert _scripts_for_action(scripts, "resume") == []


async def test_no_container_of_that_name_is_rejected(create_mock_kind_node):
    scripts, _ = create_mock_kind_node(container_ids=[])

    with pytest.raises(RuntimeError, match="exactly one running container named 'rabbit'"):
        async with paused_k8s_container("simcore", "rabbit"):
            pytest.fail("there is no container to freeze")

    assert _scripts_for_action(scripts, "pause") == []


async def test_two_containers_of_that_name_are_rejected(create_mock_kind_node):
    scripts, _ = create_mock_kind_node(container_ids=[_CONTAINER_ID, "5e6f7a8b"])

    with pytest.raises(RuntimeError, match="exactly one running container named 'rabbit'"):
        async with paused_k8s_container("simcore", "rabbit"):
            pytest.fail("freezing either container would be arbitrary")

    assert _scripts_for_action(scripts, "pause") == []


async def test_multiple_kind_nodes_are_rejected(create_mock_kind_node):
    scripts, _ = create_mock_kind_node(node_ids=[_NODE_ID, "simcore-worker"])

    with pytest.raises(RuntimeError, match="exactly one running node in kind cluster"):
        async with paused_k8s_container("simcore", "rabbit"):
            pytest.fail("there are multiple nodes to choose from")

    assert not scripts
