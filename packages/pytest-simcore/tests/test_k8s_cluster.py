from types import SimpleNamespace
from typing import Any

import pytest
from pytest_simcore.k8s_cluster import _reject_xdist_worker

pytest_plugins = ["pytester"]


def test_k8s_cluster_rejects_xdist_workers():
    request: Any = SimpleNamespace(config=SimpleNamespace(workerinput={"workerid": "gw0"}))

    with pytest.raises(pytest.UsageError, match="xdist"):
        _reject_xdist_worker(request)


def test_k8s_cluster_accepts_a_plain_session():
    request: Any = SimpleNamespace(config=SimpleNamespace(workerinput=None))

    _reject_xdist_worker(request)


def test_k8s_workloads_follow_each_modules_service_selection(pytester: pytest.Pytester):
    pytester.makeconftest(
        """
        import subprocess
        import pytest

        pytest_plugins = ["pytest_simcore.k8s_cluster"]

        @pytest.fixture(scope="session")
        def k8s_cluster():
            pass

        @pytest.fixture(scope="session")
        def osparc_simcore_k8s_dir(tmp_path_factory):
            return tmp_path_factory.mktemp("k8s")

        @pytest.fixture(scope="session")
        def keep_docker_up():
            return False

        @pytest.fixture(scope="session", autouse=True)
        def record_make_commands():
            commands = []
            with pytest.MonkeyPatch.context() as monkeypatch:
                def run(cmd, **kwargs):
                    commands.append((cmd[3], cmd[4]))
                    return subprocess.CompletedProcess(cmd, 0)
                monkeypatch.setattr(subprocess, "run", run)
                yield
            assert commands == [
                ("helmfile-ops-apply", "RELEASE=rabbit"),
                ("helmfile-ops-destroy", "RELEASE=rabbit"),
                ("helmfile-ops-apply", "RELEASE=redis"),
                ("helmfile-ops-apply", "RELEASE=postgres"),
                ("helmfile-ops-destroy", "RELEASE=postgres"),
                ("helmfile-ops-destroy", "RELEASE=redis"),
            ]
        """
    )
    pytester.makepyfile(
        test_a="""
        pytest_simcore_core_services_selection = ["rabbit"]
        pytest_simcore_ops_services_selection = []

        def test_services(k8s_ops_workloads):
            assert k8s_ops_workloads == ["rabbit"]
        """,
        test_b="""
        pytest_simcore_core_services_selection = ["redis"]
        pytest_simcore_ops_services_selection = ["postgres"]

        def test_services(k8s_ops_workloads):
            assert k8s_ops_workloads == ["redis", "postgres"]
        """,
    )

    pytester.runpytest("-q").assert_outcomes(passed=2)
