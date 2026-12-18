# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

from collections.abc import Callable

import pytest
from aws_library.ec2 import EC2InstanceData
from pydantic import AnyUrl
from simcore_service_clusters_keeper.core.errors import EC2InvalidDnsNameError
from simcore_service_clusters_keeper.utils.dask import get_scheduler_url


def test_get_scheduler_url(
    fake_ec2_instance_data: Callable[..., EC2InstanceData],
):
    instance_data = fake_ec2_instance_data(aws_private_dns="ip-10-0-0-1.ec2.internal")

    assert get_scheduler_url(instance_data) == AnyUrl("tls://ip-10-0-0-1.ec2.internal:8786")


def test_get_scheduler_url_raises_without_private_dns_name(
    fake_ec2_instance_data: Callable[..., EC2InstanceData],
):
    # AWS can report an instance before it has a private DNS name
    instance_data = fake_ec2_instance_data(aws_private_dns=None)

    with pytest.raises(EC2InvalidDnsNameError):
        get_scheduler_url(instance_data)
