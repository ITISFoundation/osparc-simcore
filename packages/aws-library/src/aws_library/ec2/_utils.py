from textwrap import dedent
from typing import TYPE_CHECKING

from types_aiobotocore_ec2 import EC2Client
from types_aiobotocore_ec2.type_defs import (
    InstanceTypeDef,
    SubnetTypeDef,
    TagTypeDef,
)

from ._errors import EC2TooManyInstancesError
from ._models import EC2InstanceConfig, EC2InstanceData, EC2Tags

if TYPE_CHECKING:
    from ._client import SimcoreEC2API


def compose_user_data(startup_script: str, *, run_on_every_boot: bool) -> str:
    """Compose EC2 user data script.

    Arguments:
        startup_script -- the bash script to run
        run_on_every_boot -- if True, uses MIME multi-part format with text/x-shellscript-per-boot
                            so script runs on every boot (e.g., warm buffer restarts).
                            If False, uses plain bash script that runs once (default for cold-start).

    Returns:
        Base64-compatible user data string
    """
    if not run_on_every_boot:
        # Default behavior: plain bash script runs once on first boot
        return dedent(
            f"""\
#!/bin/bash
{startup_script}
"""
        )

    # MIME multi-part format for per-boot execution (e.g., warm buffer restarts)
    # text/x-shellscript-per-boot runs on every boot, not just first launch
    boundary = "===============SIMCORE_BOUNDARY=="
    return dedent(
        f"""\
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="{boundary}"

--{boundary}
Content-Type: text/x-shellscript-per-boot; charset="us-ascii"

#!/bin/bash
{startup_script}
--{boundary}--
"""
    )


def _to_ec2_tags(tags: list[TagTypeDef]) -> EC2Tags:
    """Collect the AWS tags that have both a key and a value"""
    tags_map: EC2Tags = {}
    for tag in tags:
        key = tag.get("Key")
        value = tag.get("Value")
        if key is not None and value is not None:
            tags_map[key] = value
    return tags_map


async def ec2_instance_data_from_aws_instance(
    ec2_client: SimcoreEC2API,
    instance: InstanceTypeDef,
) -> EC2InstanceData:
    assert "LaunchTime" in instance  # nosec
    assert "InstanceId" in instance  # nosec
    assert "InstanceType" in instance  # nosec
    assert "State" in instance  # nosec
    assert "Name" in instance["State"]  # nosec
    ec2_instance_types = await ec2_client.get_ec2_instance_capabilities({instance["InstanceType"]})
    assert len(ec2_instance_types) == 1  # nosec
    assert "Tags" in instance  # nosec
    return EC2InstanceData(
        launch_time=instance["LaunchTime"],
        id=instance["InstanceId"],
        # AWS reports an empty PrivateDnsName until it has assigned a hostname
        aws_private_dns=instance.get("PrivateDnsName") or None,
        aws_public_ip=instance.get("PublicIpAddress", None),
        type=instance["InstanceType"],
        state=instance["State"]["Name"],
        resources=ec2_instance_types[0].resources,
        tags=_to_ec2_tags(instance["Tags"]),
    )


async def check_max_number_of_instances_not_exceeded(
    ec2_client: SimcoreEC2API,
    instance_config: EC2InstanceConfig,
    *,
    required_number_instances: int,
    max_total_number_of_instances: int,
) -> None:
    current_instances = await ec2_client.get_instances(key_names=[instance_config.key_name], tags=instance_config.tags)
    if len(current_instances) + required_number_instances > max_total_number_of_instances:
        raise EC2TooManyInstancesError(num_instances=max_total_number_of_instances)


async def get_subnet_capacity(aioboto_ec2_client: EC2Client, *, subnet_ids: list[str]) -> dict[str, int]:
    subnets = await aioboto_ec2_client.describe_subnets(SubnetIds=subnet_ids)
    assert "Subnets" in subnets  # nosec
    subnet_id_to_subnet_map: dict[str, SubnetTypeDef] = {
        subnet["SubnetId"]: subnet  # pyright: ignore[reportTypedDictNotRequiredAccess]
        for subnet in subnets["Subnets"]
    }
    # preserve the order of instance_config.subnet_ids

    subnet_id_to_available_ips: dict[str, int] = {
        subnet_id: subnet_id_to_subnet_map[subnet_id]["AvailableIpAddressCount"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
        for subnet_id in subnet_ids
    }
    return subnet_id_to_available_ips


async def get_subnet_azs(aioboto_ec2_client: EC2Client, *, subnet_ids: list[str]) -> list[str]:
    subnets = await aioboto_ec2_client.describe_subnets(SubnetIds=subnet_ids)
    assert "Subnets" in subnets  # nosec
    subnet_id_to_subnet_map: dict[str, SubnetTypeDef] = {
        subnet["SubnetId"]: subnet  # pyright: ignore[reportTypedDictNotRequiredAccess]
        for subnet in subnets["Subnets"]
    }
    # preserve the order of instance_config.subnet_ids

    subnet_azs: list[str] = [
        subnet_id_to_subnet_map[subnet_id]["AvailabilityZone"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
        for subnet_id in subnet_ids
    ]
    return subnet_azs
