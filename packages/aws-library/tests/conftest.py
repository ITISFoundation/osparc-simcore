# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-import
from pathlib import Path
from unittest import mock

import aws_library
import pytest
from aws_library.ec2 import EC2InstanceType, Resources, SimcoreEC2API
from pydantic import ByteSize
from pytest_mock import MockerFixture
from settings_library.ec2 import EC2Settings

pytest_plugins = [
    "pytest_simcore.aws_ec2_service",
    "pytest_simcore.aws_s3_service",
    "pytest_simcore.aws_server",
    "pytest_simcore.aws_ssm_service",
    "pytest_simcore.environment_configs",
    "pytest_simcore.file_extra",
    "pytest_simcore.logging",
    "pytest_simcore.pydantic_models",
    "pytest_simcore.pytest_global_environs",
    "pytest_simcore.repository_paths",
]


@pytest.fixture(scope="session")
def package_dir() -> Path:
    pdir = Path(aws_library.__file__).resolve().parent
    assert pdir.exists()
    return pdir


@pytest.fixture
def ec2_settings(mocked_ec2_server_settings: EC2Settings) -> EC2Settings:
    return mocked_ec2_server_settings


@pytest.fixture
def mocked_ec2_api(mocker: MockerFixture) -> mock.AsyncMock:
    """SimcoreEC2API that resolves instance capabilities without calling AWS"""
    ec2_client = mocker.AsyncMock(spec=SimcoreEC2API)
    ec2_client.get_ec2_instance_capabilities.return_value = [
        EC2InstanceType(name="t3.small", resources=Resources(cpus=1, ram=ByteSize(1024**3)))
    ]
    return ec2_client
