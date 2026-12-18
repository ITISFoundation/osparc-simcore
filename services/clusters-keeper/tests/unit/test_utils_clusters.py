# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import random
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from aws_library.ec2 import (
    AWSTagKey,
    AWSTagValue,
    EC2InstanceBootSpecific,
    EC2InstanceData,
)
from common_library.json_serialization import json_dumps
from faker import Faker
from models_library.api_schemas_clusters_keeper.clusters import ClusterState
from models_library.clusters import (
    ClusterAuthentication,
    NoAuthentication,
    TLSAuthentication,
)
from models_library.users import UserID
from models_library.wallets import WalletID
from pydantic import AnyUrl, ByteSize, TypeAdapter
from pytest_simcore.helpers.monkeypatch_envs import EnvVarsDict, setenvs_from_dict
from settings_library.rabbit import RabbitSettings
from simcore_service_clusters_keeper.core.settings import ApplicationSettings
from simcore_service_clusters_keeper.utils.clusters import (
    _prepare_environment_variables,
    create_cluster_from_ec2_instance,
    create_deploy_cluster_stack_script,
    create_startup_script,
)
from types_aiobotocore_ec2.literals import InstanceStateNameType

pytest_simcore_core_services_selection = [
    "rabbit",
]

pytest_simcore_ops_services_selection = []


@pytest.fixture
def cluster_machines_name_prefix(faker: Faker) -> str:
    return faker.pystr()


@pytest.fixture
def ec2_boot_specs(app_settings: ApplicationSettings) -> EC2InstanceBootSpecific:
    assert app_settings.CLUSTERS_KEEPER_PRIMARY_EC2_INSTANCES
    ec2_boot_specs = next(
        iter(app_settings.CLUSTERS_KEEPER_PRIMARY_EC2_INSTANCES.PRIMARY_EC2_INSTANCES_ALLOWED_TYPES.values())
    )
    assert isinstance(ec2_boot_specs, EC2InstanceBootSpecific)
    return ec2_boot_specs


@pytest.fixture(params=[TLSAuthentication, NoAuthentication])
def backend_cluster_auth(
    request: pytest.FixtureRequest,
) -> ClusterAuthentication:
    return request.param


@pytest.fixture
def app_environment(
    app_environment: EnvVarsDict,
    monkeypatch: pytest.MonkeyPatch,
    backend_cluster_auth: ClusterAuthentication,
) -> EnvVarsDict:
    return app_environment | setenvs_from_dict(
        monkeypatch,
        {
            "CLUSTERS_KEEPER_COMPUTATIONAL_BACKEND_DEFAULT_CLUSTER_AUTH": json_dumps(
                TLSAuthentication.model_json_schema()["examples"][0]
                if isinstance(backend_cluster_auth, TLSAuthentication)
                else NoAuthentication.model_json_schema()["examples"][0]
            )
        },
    )


def test_create_startup_script(
    disabled_rabbitmq: None,
    mocked_ec2_server_envs: EnvVarsDict,
    mocked_ssm_server_envs: EnvVarsDict,
    mocked_redis_server: None,
    app_settings: ApplicationSettings,
    ec2_boot_specs: EC2InstanceBootSpecific,
):
    startup_script = create_startup_script(
        app_settings,
        ec2_boot_specific=ec2_boot_specs,
    )
    assert isinstance(startup_script, str)
    assert len(ec2_boot_specs.custom_boot_scripts) > 0
    for boot_script in ec2_boot_specs.custom_boot_scripts:
        assert boot_script in startup_script


def test_create_deploy_cluster_stack_script(
    disabled_rabbitmq: None,
    mocked_ec2_server_envs: EnvVarsDict,
    mocked_ssm_server_envs: EnvVarsDict,
    mocked_redis_server: None,
    app_settings: ApplicationSettings,
    cluster_machines_name_prefix: str,
    clusters_keeper_docker_compose: dict[str, Any],
):
    additional_custom_tags = {
        TypeAdapter(AWSTagKey).validate_python("pytest-tag-key"): TypeAdapter(AWSTagValue).validate_python(
            "pytest-tag-value"
        )
    }
    deploy_script = create_deploy_cluster_stack_script(
        app_settings,
        cluster_machines_name_prefix=cluster_machines_name_prefix,
        additional_custom_tags=additional_custom_tags,
    )
    assert isinstance(deploy_script, str)
    # we have commands to pipe into a docker-compose file
    assert " | base64 -d > /docker-compose.yml" in deploy_script
    # we have commands to init a docker-swarm
    assert "docker swarm init --default-addr-pool" in deploy_script
    # we have commands to deploy a stack
    assert "docker stack deploy --with-registry-auth --compose-file=/docker-compose.yml dask_stack" in deploy_script
    # before that we have commands that setup ENV variables, let's check we have all of them
    # as defined in the docker-compose
    # let's get what was set in the startup script and compare with the expected one of the docker-compose
    startup_script_envs_definition = deploy_script.splitlines()[-1].split("docker stack deploy")[0].strip()
    assert startup_script_envs_definition
    # Use regular expression to split the string into key-value pairs (courtesy of chatGPT)
    startup_script_key_value_pairs: list[tuple[str, str]] = re.findall(
        r"(\S+)=([\S\s]+?)(?=\S+=|$)", startup_script_envs_definition
    )
    startup_script_env_keys_names = [key for key, _ in startup_script_key_value_pairs]
    # docker-compose expected values
    docker_compose_expected_environment: dict[str, str] = {}
    assert "services" in clusters_keeper_docker_compose
    assert isinstance(clusters_keeper_docker_compose["services"], dict)
    for service_details in clusters_keeper_docker_compose["services"].values():
        if "environment" in service_details:
            assert isinstance(service_details["environment"], dict)
            docker_compose_expected_environment |= service_details["environment"]

    # check the expected environment variables are set so the docker-compose will be complete (we define enough)
    expected_env_keys = [
        v[2:-1].split(":")[0]
        for v in docker_compose_expected_environment.values()
        if isinstance(v, str) and v.startswith("${")
    ] + ["DOCKER_IMAGE_TAG"]
    for env_key in expected_env_keys:
        assert env_key in startup_script_env_keys_names, f"{env_key} is missing from startup script! please adjust"

    # check we do not define "too much"
    for env_key in startup_script_env_keys_names:
        assert env_key in expected_env_keys

    # check lists have \" written in them
    list_settings = [
        "WORKERS_EC2_INSTANCES_SECURITY_GROUP_IDS",
    ]
    assert all(re.search(rf"{i}=\[(\\\".+\\\")*\]", deploy_script) for i in list_settings)

    # check dicts have \' in front
    dict_settings = [
        "WORKERS_EC2_INSTANCES_ALLOWED_TYPES",
        "WORKERS_EC2_INSTANCES_CUSTOM_TAGS",
    ]
    assert all(re.search(rf"{i}=\'{{(\".+\":\s\".*\")+}}\'", deploy_script) for i in dict_settings)

    # check that the RabbitMQ settings are null since rabbit is disabled
    assert re.search(r"AUTOSCALING_RABBITMQ=null", deploy_script)

    # check that the KMS settings are null since KMS is disabled by default
    assert re.search(r"DASK_SIDECAR_KMS=null", deploy_script)

    # check the additional tags are in
    assert all(f'"{key}": "{value}"' in deploy_script for key, value in additional_custom_tags.items())


@pytest.fixture(params=["default", "custom"], ids=["defaultRabbitMQ", "specialClusterRabbitMQ"])
def rabbitmq_settings_fixture(
    app_environment: EnvVarsDict,
    enabled_rabbitmq: RabbitSettings,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    faker: Faker,
) -> RabbitSettings | None:
    if request.param == "custom":
        # Create random RabbitMQ settings using faker
        custom_rabbit_settings = random.choice(  # noqa: S311
            RabbitSettings.model_json_schema()["examples"]
        )
        monkeypatch.setenv("PRIMARY_EC2_INSTANCES_RABBIT", json_dumps(custom_rabbit_settings))
        return RabbitSettings.model_validate(custom_rabbit_settings)
    assert request.param == "default"
    return enabled_rabbitmq


def test_rabbitmq_settings_are_passed_with_password_clear(
    docker_swarm: None,
    rabbitmq_settings_fixture: RabbitSettings | None,
    mocked_ec2_server_envs: EnvVarsDict,
    mocked_ssm_server_envs: EnvVarsDict,
    mocked_redis_server: None,
    app_settings: ApplicationSettings,
    cluster_machines_name_prefix: str,
    clusters_keeper_docker_compose: dict[str, Any],
):
    assert app_settings.CLUSTERS_KEEPER_RABBITMQ
    assert app_settings.CLUSTERS_KEEPER_PRIMARY_EC2_INSTANCES
    assert rabbitmq_settings_fixture == app_settings.CLUSTERS_KEEPER_PRIMARY_EC2_INSTANCES.PRIMARY_EC2_INSTANCES_RABBIT

    additional_custom_tags = {
        TypeAdapter(AWSTagKey).validate_python("pytest-tag-key"): TypeAdapter(AWSTagValue).validate_python(
            "pytest-tag-value"
        )
    }
    deploy_script = create_deploy_cluster_stack_script(
        app_settings,
        cluster_machines_name_prefix=cluster_machines_name_prefix,
        additional_custom_tags=additional_custom_tags,
    )
    assert isinstance(deploy_script, str)

    match = re.search(r"AUTOSCALING_RABBITMQ=\'({.*?})\'", deploy_script)
    assert match, "AUTOSCALING_RABBITMQ is not present in the deploy script!"
    autoscaling_rabbitmq = match.group(1)
    passed_settings = RabbitSettings.model_validate_json(autoscaling_rabbitmq)
    assert passed_settings == rabbitmq_settings_fixture


def test_create_deploy_cluster_stack_script_below_64kb(
    disabled_rabbitmq: None,
    mocked_ec2_server_envs: EnvVarsDict,
    mocked_ssm_server_envs: EnvVarsDict,
    mocked_redis_server: None,
    app_settings: ApplicationSettings,
    cluster_machines_name_prefix: str,
    clusters_keeper_docker_compose: dict[str, Any],
):
    additional_custom_tags = {
        TypeAdapter(AWSTagKey).validate_python("pytest-tag-key"): TypeAdapter(AWSTagValue).validate_python(
            "pytest-tag-value"
        )
    }
    deploy_script = create_deploy_cluster_stack_script(
        app_settings,
        cluster_machines_name_prefix=cluster_machines_name_prefix,
        additional_custom_tags=additional_custom_tags,
    )
    deploy_script_size_in_bytes = len(deploy_script.encode("utf-8"))
    assert deploy_script_size_in_bytes < 64000, (
        f"script size is {deploy_script_size_in_bytes} bytes that exceeds the SSM command of 64KB. "
        "TIP: split commands or reduce size."
    )


def test_create_startup_script_script_size_below_16kb(
    disabled_rabbitmq: None,
    mocked_ec2_server_envs: EnvVarsDict,
    mocked_ssm_server_envs: EnvVarsDict,
    mocked_redis_server: None,
    app_settings: ApplicationSettings,
    cluster_machines_name_prefix: str,
    clusters_keeper_docker_compose: dict[str, Any],
    ec2_boot_specs: EC2InstanceBootSpecific,
):
    startup_script = create_startup_script(
        app_settings,
        ec2_boot_specific=ec2_boot_specs,
    )
    script_size_in_bytes = len(startup_script.encode("utf-8"))

    print(f"current script size is {TypeAdapter(ByteSize).validate_python(script_size_in_bytes).human_readable()}")
    # NOTE: EC2 user data cannot be above 16KB, we keep some margin here
    assert script_size_in_bytes < 15 * 1024


def test__prepare_environment_variables_defines_all_envs_for_docker_compose(
    disabled_rabbitmq: None,
    mocked_ec2_server_envs: EnvVarsDict,
    mocked_ssm_server_envs: EnvVarsDict,
    mocked_redis_server: None,
    app_settings: ApplicationSettings,
    cluster_machines_name_prefix: str,
    clusters_keeper_docker_compose_file: Path,
):
    additional_custom_tags = {
        TypeAdapter(AWSTagKey).validate_python("pytest-tag-key"): TypeAdapter(AWSTagValue).validate_python(
            "pytest-tag-value"
        )
    }
    environment_variables = _prepare_environment_variables(
        app_settings,
        cluster_machines_name_prefix=cluster_machines_name_prefix,
        additional_custom_tags=additional_custom_tags,
    )
    assert environment_variables
    process = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "docker",
            "compose",
            "--dry-run",
            f"--file={clusters_keeper_docker_compose_file}",
            "up",
        ],
        capture_output=True,
        check=True,
        env={e.split("=", maxsplit=1)[0]: e.split("=", maxsplit=1)[1] for e in environment_variables},
    )
    assert process
    assert process.stderr
    _ENV_VARIABLE_NOT_SET_ERROR = "variable is not set"
    assert _ENV_VARIABLE_NOT_SET_ERROR not in process.stderr.decode()
    assert process.stdout


@pytest.mark.parametrize(
    "ec2_state, expected_cluster_state",
    [
        ("pending", ClusterState.STARTED),
        ("running", ClusterState.RUNNING),
        ("shutting-down", ClusterState.STOPPED),
        ("stopped", ClusterState.STOPPED),
        ("stopping", ClusterState.STOPPED),
        ("terminated", ClusterState.STOPPED),
        ("whatever", ClusterState.STOPPED),
    ],
)
@pytest.mark.parametrize(
    "authentication",
    [
        NoAuthentication(),
        TLSAuthentication(**TLSAuthentication.model_json_schema()["examples"][0]),
    ],
)
def test_create_cluster_from_ec2_instance(
    fake_ec2_instance_data: Callable[..., EC2InstanceData],
    faker: Faker,
    ec2_state: InstanceStateNameType,
    expected_cluster_state: ClusterState,
    authentication: ClusterAuthentication,
):
    instance_data = fake_ec2_instance_data(state=ec2_state)
    endpoint = AnyUrl(f"tls://{instance_data.aws_private_dns}:8786")
    cluster_instance = create_cluster_from_ec2_instance(
        instance_data,
        UserID(faker.pyint()),
        WalletID(faker.pyint()),
        endpoint=endpoint,
        dask_scheduler_ready=faker.pybool(),
        cluster_auth=authentication,
        max_cluster_start_time=faker.time_delta(),
    )
    assert cluster_instance
    assert cluster_instance.state is expected_cluster_state
    assert cluster_instance.authentication == authentication
    assert cluster_instance.endpoint == endpoint


@pytest.mark.parametrize(
    "ec2_state, expected_cluster_state",
    [
        ("pending", ClusterState.STARTED),
        # transient state: AWS can keep an instance without a private DNS name even after it booted
        ("running", ClusterState.RUNNING),
    ],
)
def test_create_cluster_from_ec2_instance_without_endpoint(
    fake_ec2_instance_data: Callable[..., EC2InstanceData],
    faker: Faker,
    ec2_state: InstanceStateNameType,
    expected_cluster_state: ClusterState,
):
    # without a private DNS name the instance's dask scheduler cannot be reached
    instance_data = fake_ec2_instance_data(state=ec2_state, aws_private_dns=None)
    cluster_instance = create_cluster_from_ec2_instance(
        instance_data,
        UserID(faker.pyint()),
        WalletID(faker.pyint()),
        endpoint=None,
        dask_scheduler_ready=False,
        cluster_auth=NoAuthentication(),
        max_cluster_start_time=faker.time_delta(),
    )
    assert cluster_instance.endpoint is None
    assert cluster_instance.state is expected_cluster_state
    assert cluster_instance.dask_scheduler_ready is False
