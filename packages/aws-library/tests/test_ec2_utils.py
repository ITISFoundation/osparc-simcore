# pylint:disable=redefined-outer-name

import datetime as dt

import pytest
from aws_library.ec2 import SimcoreEC2API
from aws_library.ec2._utils import compose_user_data, ec2_instance_data_from_aws_instance
from faker import Faker
from types_aiobotocore_ec2.type_defs import InstanceTypeDef, TagTypeDef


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


def _pending_aws_instance(private_dns_name: str | None, *, tags: list[TagTypeDef] | None = None) -> InstanceTypeDef:
    instance: InstanceTypeDef = {
        "InstanceId": "i-0123456789abcdef0",
        "InstanceType": "t3.small",
        "LaunchTime": dt.datetime(2026, 12, 15, tzinfo=dt.UTC),
        "State": {"Name": "pending"},
        "Tags": [] if tags is None else tags,
    }
    if private_dns_name is not None:
        instance["PrivateDnsName"] = private_dns_name
    return instance


@pytest.mark.parametrize(
    "private_dns_name,expected_dns",
    [
        pytest.param("", None, id="aws-reports-an-empty-name-while-not-yet-assigned"),
        pytest.param(None, None, id="aws-omits-the-name-while-not-yet-assigned"),
        pytest.param("ip-10-0-0-1.ec2.internal", "ip-10-0-0-1.ec2.internal", id="name-already-assigned"),
    ],
)
async def test_ec2_instance_data_from_aws_instance_private_dns_name(
    simcore_ec2_api: SimcoreEC2API,
    private_dns_name: str | None,
    expected_dns: str | None,
):
    """AWS can report an instance before having assigned it a private DNS name"""
    ec2_instance = await ec2_instance_data_from_aws_instance(simcore_ec2_api, _pending_aws_instance(private_dns_name))

    assert ec2_instance.aws_private_dns == expected_dns


async def test_ec2_instance_data_from_aws_instance_tags(simcore_ec2_api: SimcoreEC2API, faker: Faker):
    """AWS reports the tags as a list of key/value pairs"""
    key, value = faker.pystr(), faker.pystr()
    instance = _pending_aws_instance(
        "ip-10-0-0-1.ec2.internal",
        tags=[{"Key": key, "Value": value}, {"Key": faker.pystr()}, {"Value": faker.pystr()}],
    )

    ec2_instance = await ec2_instance_data_from_aws_instance(simcore_ec2_api, instance)

    assert ec2_instance.tags == {key: value}
