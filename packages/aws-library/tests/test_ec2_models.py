# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable


from collections.abc import Callable

import pytest
from aws_library.ec2._models import (
    AWSTagKey,
    AWSTagValue,
    EC2InstanceBootSpecific,
    EC2InstanceData,
    InstancePrivateDNSName,
    Resources,
)
from faker import Faker
from pydantic import ByteSize, TypeAdapter, ValidationError


@pytest.mark.parametrize(
    "a,b,a_greater_or_equal_than_b",
    [
        (
            Resources(cpus=0.2, ram=ByteSize(0)),
            Resources(cpus=0.1, ram=ByteSize(0)),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(0)),
            Resources(cpus=0.1, ram=ByteSize(0)),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=0.1, ram=ByteSize(0)),
            True,
        ),
        (
            Resources(cpus=0.05, ram=ByteSize(1)),
            Resources(cpus=0.1, ram=ByteSize(0)),
            False,  # CPU is smaller
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(0)),
            Resources(cpus=0.1, ram=ByteSize(1)),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(0), generic_resources={"GPU": 1}),
            Resources(cpus=0.1, ram=ByteSize(1)),
            False,  # RAM is smaller
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=0.1, ram=ByteSize(1)),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 2}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 2}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": "2"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 2}),
            False,  # string resources are not comparable so "2" is NOT considered larger
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            Resources(cpus=0.1, ram=ByteSize(1)),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "no"}),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "no"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            False,
        ),
    ],
    ids=str,
)
def test_resources_ge_operator(a: Resources, b: Resources, a_greater_or_equal_than_b: bool):
    assert (a >= b) is a_greater_or_equal_than_b


@pytest.mark.parametrize(
    "a,b,a_greater_than_b",
    [
        (
            Resources(cpus=0.2, ram=ByteSize(0)),
            Resources(cpus=0.1, ram=ByteSize(0)),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(0)),
            Resources(cpus=0.1, ram=ByteSize(0)),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=0.1, ram=ByteSize(0)),
            True,
        ),
        (
            Resources(cpus=0.05, ram=ByteSize(1)),
            Resources(cpus=0.1, ram=ByteSize(0)),
            False,  # CPU is smaller
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(0)),
            Resources(cpus=0.1, ram=ByteSize(1)),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(0), generic_resources={"GPU": 1}),
            Resources(cpus=0.1, ram=ByteSize(1)),
            False,  # ram is not enough
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=0.1, ram=ByteSize(1)),
            True,
        ),
        (
            Resources(cpus=15, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=20, ram=ByteSize(128)),
            False,  # NOTE: CPU and RAM are not enough
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 2}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 2}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 2}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": "2"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 2}),
            False,  # string resources are not comparable, so a is not greater than b
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            Resources(cpus=0.1, ram=ByteSize(1)),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "no"}),
            True,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "no"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"SSE": "yes"}),
            False,
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": "custom-gpu"}),
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": "custom-gpu"}),
            False,  # equal non-comparable (and non-boolean) strings -> not greater, resources are equal
        ),
    ],
    ids=str,
)
def test_resources_gt_operator(a: Resources, b: Resources, a_greater_than_b: bool):
    assert (a > b) is a_greater_than_b


@pytest.mark.parametrize(
    "a,b,result",
    [
        (
            Resources(cpus=0, ram=ByteSize(0)),
            Resources(cpus=1, ram=ByteSize(34)),
            Resources(cpus=1, ram=ByteSize(34)),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=1, ram=ByteSize(34)),
            Resources(cpus=1.1, ram=ByteSize(35)),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=1, ram=ByteSize(34)),
            Resources(cpus=1.1, ram=ByteSize(35), generic_resources={"GPU": 1}),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=1, ram=ByteSize(34), generic_resources={"GPU": 1}),
            Resources(cpus=1.1, ram=ByteSize(35), generic_resources={"GPU": 1}),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=1, ram=ByteSize(34), generic_resources={"GPU": 1}),
            Resources(cpus=1.1, ram=ByteSize(35), generic_resources={"GPU": 2}),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1, "SSE": "yes"}),
            Resources(cpus=1, ram=ByteSize(34), generic_resources={"GPU": 1}),
            Resources(cpus=1.1, ram=ByteSize(35), generic_resources={"GPU": 2}),
        ),  # string resources are not summed
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": "1"}),
            Resources(cpus=1, ram=ByteSize(34), generic_resources={"GPU": 1}),
            Resources(
                cpus=1.1,
                ram=ByteSize(35),
            ),
        ),  # string resources are ignored in summation
    ],
    ids=str,
)
def test_resources_add(a: Resources, b: Resources, result: Resources):
    assert a + b == result
    a += b
    assert a == result


def test_resources_create_as_empty():
    assert Resources.create_as_empty() == Resources(cpus=0, ram=ByteSize(0), generic_resources={})


@pytest.mark.parametrize(
    "a,b,result",
    [
        (
            Resources(cpus=0, ram=ByteSize(34)),
            Resources(cpus=1, ram=ByteSize(0)),
            Resources.model_construct(cpus=-1, ram=ByteSize(34)),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(34)),
            Resources(cpus=1, ram=ByteSize(1)),
            Resources.model_construct(cpus=-0.9, ram=ByteSize(33)),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=1, ram=ByteSize(34)),
            Resources.model_construct(cpus=-0.9, ram=ByteSize(-33), generic_resources={"GPU": 1}),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1)),
            Resources(cpus=1, ram=ByteSize(34), generic_resources={"GPU": 1}),
            Resources.model_construct(cpus=-0.9, ram=ByteSize(-33), generic_resources={"GPU": -1}),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1}),
            Resources(cpus=1, ram=ByteSize(34), generic_resources={"GPU": 1}),
            Resources.model_construct(cpus=-0.9, ram=ByteSize(-33), generic_resources={"GPU": 0}),
        ),
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": 1, "SSE": "yes"}),
            Resources(cpus=1, ram=ByteSize(34), generic_resources={"GPU": 1}),
            Resources.model_construct(cpus=-0.9, ram=ByteSize(-33), generic_resources={"GPU": 0}),
        ),  # string resources are not summed
        (
            Resources(cpus=0.1, ram=ByteSize(1), generic_resources={"GPU": "1"}),
            Resources(cpus=1, ram=ByteSize(34), generic_resources={"GPU": 1}),
            Resources.model_construct(cpus=-0.9, ram=ByteSize(-33)),
        ),  # string resources are ignored in summation
        (
            Resources(cpus=14.6, ram=ByteSize(29850022707), generic_resources={}),
            Resources(cpus=14.6, ram=ByteSize(29850022707), generic_resources={}),
            Resources(cpus=0, ram=ByteSize(0), generic_resources={}),
        ),
    ],
)
def test_resources_sub(a: Resources, b: Resources, result: Resources):
    assert a - b == result
    a -= b
    assert a == result


def test_resources_flat_dict():
    r = Resources(cpus=0.1, ram=ByteSize(1024), generic_resources={"GPU": 2, "SSE": "yes"})
    flat = r.as_flat_dict()
    assert flat == {"cpus": 0.1, "ram": 1024, "GPU": 2, "SSE": "yes"}

    reconstructed = Resources.from_flat_dict(flat)
    assert reconstructed == r

    # test with mapping
    flat_with_other_names = {"CPU": 0.1, "RAM": 1024, "GPU": 2, "SSE": "yes"}
    reconstructed2 = Resources.from_flat_dict(flat_with_other_names, mapping={"CPU": "cpus", "RAM": "ram"})
    assert reconstructed2 == r


@pytest.mark.parametrize("ec2_tag_key", ["", "/", " ", ".", "..", "_index"])
def test_aws_tag_key_invalid(ec2_tag_key: str):
    # for a key it raises
    with pytest.raises(ValidationError):
        TypeAdapter(AWSTagKey).validate_python(ec2_tag_key)

    # for a value it does not
    TypeAdapter(AWSTagValue).validate_python(ec2_tag_key)


def test_instance_private_dns_name_type_alias_rejects_empty_string():
    # an empty name means AWS did not assign one yet, it is not a DNS name
    TypeAdapter(InstancePrivateDNSName).validate_python("ip-10-0-0-1.ec2.internal")
    with pytest.raises(ValidationError):
        TypeAdapter(InstancePrivateDNSName).validate_python("")


def _fake_private_dns_name(faker: Faker) -> str:
    return f"ip-{faker.ipv4().replace('.', '-')}.ec2.internal"


def test_ec2_instance_data_hashable(faker: Faker):
    launch_time = faker.date_time()
    id_ = faker.pystr()
    aws_private_dns = _fake_private_dns_name(faker)
    aws_public_ip = faker.ipv4()
    resources = Resources(cpus=faker.pyfloat(min_value=0.1), ram=ByteSize(faker.pyint(min_value=123)))

    def _create_instance(**overrides) -> EC2InstanceData:
        return EC2InstanceData(
            **(
                {
                    "launch_time": launch_time,
                    "id": id_,
                    "aws_private_dns": aws_private_dns,
                    "aws_public_ip": aws_public_ip,
                    "type": "g4dn.xlarge",
                    "state": "running",
                    "resources": resources,
                    "tags": {
                        TypeAdapter(AWSTagKey).validate_python("mytagkey"): TypeAdapter(AWSTagValue).validate_python(
                            "mytagvalue"
                        )
                    },
                }
                | overrides
            )
        )

    instance = _create_instance()
    first_set_of_ec2s = {instance}
    second_set_of_ec2s = {_create_instance(id="other-id")}
    assert instance != next(iter(second_set_of_ec2s))

    union_of_sets = first_set_of_ec2s.union(second_set_of_ec2s)
    assert len(union_of_sets) == 2
    assert instance in union_of_sets
    assert next(iter(second_set_of_ec2s)) in union_of_sets

    # instances with equal fields are equal and collapse in a set
    assert _create_instance() == instance
    assert len({instance, _create_instance()}) == 1


@pytest.mark.parametrize("aws_private_dns", [None, ""])
def test_ec2_instance_data_without_private_dns_name(faker: Faker, aws_private_dns: str | None):
    # EC2 reports an empty PrivateDnsName until it assigns a hostname, and an empty name is not
    # a DNS name
    instance = EC2InstanceData(
        launch_time=faker.date_time(),
        id=faker.pystr(),
        aws_private_dns=aws_private_dns,
        aws_public_ip=None,
        type="g4dn.xlarge",
        state="running",
        resources=Resources(cpus=1, ram=ByteSize(123)),
        tags={},
    )
    assert instance.aws_private_dns is None
    assert instance.has_private_dns_name is False


@pytest.mark.parametrize(
    "aws_private_dns, expected_has_dns_name",
    [
        (None, False),
        ("", False),
        ("ip-10-0-0-1.ec2.internal", True),
    ],
)
def test_ec2_instance_data_has_private_dns_name(
    fake_ec2_instance_data: Callable[..., EC2InstanceData],
    aws_private_dns: str | None,
    expected_has_dns_name: bool,
):
    instance = fake_ec2_instance_data(aws_private_dns=aws_private_dns)
    assert instance.has_private_dns_name is expected_has_dns_name


def test_ec2_instance_boot_specific_with_invalid_custom_script(faker: Faker):
    valid_model = EC2InstanceBootSpecific.model_json_schema()["examples"][0]
    invalid_model = {**valid_model, "custom_boot_scripts": ["echo 'missing end quote"]}

    with pytest.raises(ValueError, match="Invalid bash call"):
        EC2InstanceBootSpecific(**invalid_model)


def test_ec2_instance_boot_specific_with_valid_custom_script(faker: Faker):
    valid_model = EC2InstanceBootSpecific.model_json_schema()["examples"][0]
    model_with_valid_script = {**valid_model, "custom_boot_scripts": ["echo 'all good here'"]}

    instance = EC2InstanceBootSpecific(**model_with_valid_script)

    assert instance.custom_boot_scripts == ["echo 'all good here'"]
