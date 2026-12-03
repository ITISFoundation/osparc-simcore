"""Pins the k8s pause backend to freezing and thawing the pod container in the kind node.

A test that believes a broker is paused must never run against a running one, so the helper has
to verify the freeze instead of trusting the `ctr` exit code, and it has to thaw even when the
test body raises.
"""

# pylint: disable=redefined-outer-name

import re
from collections.abc import Callable, Sequence

import pytest
from pytest_simcore.helpers import k8s_paused_container

_RUNNING_PROCESS_STATE: str = "S (sleeping)"
_FROZEN_PROCESS_STATE: str = "T (stopped)"
_CONTAINER_ID: str = "1a2b3c4d"
_NODE: str = "simcore-control-plane"
_PAUSE_COMMAND: str = f"ctr -a /run/containerd/containerd.sock -n k8s.io tasks pause {_CONTAINER_ID}"
_RESUME_COMMAND: str = f"ctr -a /run/containerd/containerd.sock -n k8s.io tasks resume {_CONTAINER_ID}"


class _TestBodyError(RuntimeError):
    """Stands in for the paused test failing on its own"""


_TEST_BODY_ERROR_MESSAGE: str = "the test failed while the broker was paused"


class _FakeKindNode:
    """Applies the node's commands to a frozen flag and answers the queries the helper makes"""

    def __init__(
        self, container_ids: Sequence[str], *, applies_freeze: bool = True, reports_process_state: bool = True
    ) -> None:
        self._container_ids = container_ids
        self._applies_freeze = applies_freeze
        self._reports_process_state = reports_process_state
        self.scripts: list[str] = []
        self.frozen = False

    def run(self, script: str) -> str:
        self.scripts.append(script)
        if " ps --state running" in script:
            return "\n".join(self._container_ids)
        if ".info.pid" in script:
            return "42"
        if script.startswith("cat /proc/"):
            if not self._reports_process_state:
                return "Name:\tbeam.smp\nTgid:\t42\n"
            state = _FROZEN_PROCESS_STATE if self.frozen else _RUNNING_PROCESS_STATE
            return f"Name:\tbeam.smp\nState:\t{state}\n"
        if self._applies_freeze and script.endswith(f"tasks pause {_CONTAINER_ID}"):
            self.frozen = True
        elif self._applies_freeze and script.endswith(f"tasks resume {_CONTAINER_ID}"):
            self.frozen = False
        return ""

    def scripts_targeting(self, action: str) -> list[str]:
        return [script for script in self.scripts if f"tasks {action} " in script]


@pytest.fixture
def create_fake_kind_node(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _FakeKindNode]:
    def _create(
        container_ids: Sequence[str] = (_CONTAINER_ID,),
        *,
        applies_freeze: bool = True,
        reports_process_state: bool = True,
    ) -> _FakeKindNode:
        node = _FakeKindNode(container_ids, applies_freeze=applies_freeze, reports_process_state=reports_process_state)
        monkeypatch.setattr(k8s_paused_container, "_find_kind_node", lambda _cluster_name: _NODE)
        monkeypatch.setattr(k8s_paused_container, "_run_in_node", lambda _node, _script: node.run(_script))
        return node

    return _create


async def test_the_container_is_frozen_for_the_block_and_thawed_after_it(create_fake_kind_node):
    node = create_fake_kind_node()

    async with k8s_paused_container.paused_k8s_container("simcore", "rabbit"):
        assert node.frozen
        assert node.scripts_targeting("pause") == [_PAUSE_COMMAND]

    assert not node.frozen
    assert node.scripts_targeting("resume") == [_RESUME_COMMAND]


async def test_the_container_is_thawed_when_the_block_raises(create_fake_kind_node):
    node = create_fake_kind_node()

    with pytest.raises(_TestBodyError, match="failed while the broker was paused"):
        async with k8s_paused_container.paused_k8s_container("simcore", "rabbit"):
            raise _TestBodyError(_TEST_BODY_ERROR_MESSAGE)

    assert node.scripts_targeting("resume") == [_RESUME_COMMAND]


async def test_a_freeze_that_does_not_take_effect_is_rejected(create_fake_kind_node, monkeypatch):
    node = create_fake_kind_node(applies_freeze=False)
    monkeypatch.setattr(k8s_paused_container, "_FREEZE_TIMEOUT_S", 0.1)

    with pytest.raises(AssertionError, match=re.escape(f"state is '{_RUNNING_PROCESS_STATE}'")):
        async with k8s_paused_container.paused_k8s_container("simcore", "rabbit"):
            pytest.fail("the container was never frozen")

    assert not node.scripts_targeting("resume")


async def test_a_node_that_reports_no_process_state_is_rejected(create_fake_kind_node):
    node = create_fake_kind_node(reports_process_state=False)

    with pytest.raises(RuntimeError, match="one State line"):
        async with k8s_paused_container.paused_k8s_container("simcore", "rabbit"):
            pytest.fail("the process state was never read")

    assert not node.scripts_targeting("resume")


async def test_no_container_of_that_name_is_rejected(create_fake_kind_node):
    node = create_fake_kind_node(container_ids=[])

    with pytest.raises(RuntimeError, match="exactly one running container named 'rabbit'"):
        async with k8s_paused_container.paused_k8s_container("simcore", "rabbit"):
            pytest.fail("there is no container to freeze")

    assert not node.scripts_targeting("pause")


async def test_two_containers_of_that_name_are_rejected(create_fake_kind_node):
    node = create_fake_kind_node([_CONTAINER_ID, "5e6f7a8b"])

    with pytest.raises(RuntimeError, match="exactly one running container named 'rabbit'"):
        async with k8s_paused_container.paused_k8s_container("simcore", "rabbit"):
            pytest.fail("freezing either container would be arbitrary")

    assert not node.scripts_targeting("pause")
