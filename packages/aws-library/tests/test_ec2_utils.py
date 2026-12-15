import datetime as dt
from unittest import mock

import pytest
from aws_library.ec2 import EC2InstanceType, Resources, SimcoreEC2API
from aws_library.ec2._utils import compose_user_data, ec2_instance_data_from_aws_instance
from faker import Faker
from pydantic import ByteSize
from types_aiobotocore_ec2.type_defs import InstanceTypeDef


def test_compose_user_data(faker: Faker):
    """Test default (cold-start) user data format: plain bash script."""
    script = faker.pystr()
    user_data = compose_user_data(script, run_on_every_boot=False)
    assert user_data.startswith("#!/bin/bash\n")
    assert script in user_data
    assert user_data.endswith("\n")


def test_compose_user_data_run_on_every_boot(faker: Faker):
    """Test warm buffer (per-boot) user data format: MIME multi-part."""
    script = faker.pystr()
    user_data = compose_user_data(script, run_on_every_boot=True)

    # Check MIME multi-part structure
    assert user_data.startswith("MIME-Version: 1.0\n")
    assert "Content-Type: multipart/mixed; boundary=" in user_data
    assert "===============SIMCORE_BOUNDARY==" in user_data
    assert "text/x-shellscript-per-boot" in user_data

    # Check that script is included
    assert script in user_data

    # Check proper MIME boundaries
    assert user_data.count("--===============SIMCORE_BOUNDARY==") == 2  # Start and end
    assert user_data.endswith("--===============SIMCORE_BOUNDARY==--\n")


def _ec2_client_mock() -> mock.Mock:
    ec2_client = mock.create_autospec(SimcoreEC2API, spec_set=True, instance=True)
    ec2_client.get_ec2_instance_capabilities.return_value = [
        EC2InstanceType(name="t3.small", resources=Resources(cpus=1, ram=ByteSize(1024**3)))
    ]
    return ec2_client


def _aws_instance() -> InstanceTypeDef:
    return {
        "InstanceId": "i-0123456789abcdef0",
        "InstanceType": "t3.small",
        "LaunchTime": dt.datetime(2026, 12, 15, tzinfo=dt.UTC),
        "PrivateDnsName": "ip-10-0-0-1.ec2.internal",
        "State": {"Name": "pending"},
        "Tags": [],
    }


@pytest.mark.parametrize(
    "private_dns_name,expected_dns",
    [
        pytest.param("", None, id="aws-reports-an-empty-name-while-not-yet-assigned"),
        pytest.param(None, None, id="aws-omits-the-name-while-not-yet-assigned"),
        pytest.param("ip-10-0-0-1.ec2.internal", "ip-10-0-0-1.ec2.internal", id="name-already-assigned"),
    ],
)
async def test_ec2_instance_data_from_aws_instance_private_dns_name(
    private_dns_name: str | None, expected_dns: str | None
):
    """AWS can report an instance before having assigned it a private DNS name"""
    instance = _aws_instance()
    if private_dns_name is None:
        del instance["PrivateDnsName"]
    else:
        instance["PrivateDnsName"] = private_dns_name

    ec2_instance = await ec2_instance_data_from_aws_instance(_ec2_client_mock(), instance)

    assert ec2_instance.aws_private_dns == expected_dns
