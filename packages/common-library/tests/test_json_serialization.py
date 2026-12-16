# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
# pylint: disable=unused-variable

import json
from copy import deepcopy
from typing import Annotated, Any
from uuid import uuid4

import pytest
from common_library.json_serialization import (
    JsonNamespace,
    SeparatorTuple,
    json_dumps,
    json_loads,
    representation_encoder,
)
from faker import Faker
from pydantic import AnyHttpUrl, AnyUrl, BaseModel, Field, HttpUrl, TypeAdapter
from pydantic.json import pydantic_encoder

type ConstrainedFloat = Annotated[float, Field(ge=0.0, le=1.0)]


@pytest.fixture
def fake_data_dict(faker: Faker) -> dict[str, Any]:
    data = {
        "uuid_as_UUID": faker.uuid4(cast_to=None),
        "uuid_as_str": faker.uuid4(),
        "int": faker.pyint(),
        "float": faker.pyfloat(),
        "str": faker.pystr(),
        "dict": faker.pydict(),
        "list": faker.pylist(),
    }
    data["object"] = deepcopy(data)
    return data


def test_json_dump_variants():
    uuid_obj = uuid4()

    with pytest.raises(TypeError) as exc_info:
        json.dumps(uuid_obj)

    assert str(exc_info.value) == "Object of type UUID is not JSON serializable"

    assert json_dumps(uuid_obj) == json.dumps(str(uuid_obj))


def test_serialized_non_str_dict_keys():
    # tests meteorjson.OPT_NON_STR_KEYS option

    # if a dict has a key of a type other than str it will NOT raise
    json_dumps({1: "foo"})


def test_serialized_tuple_dict_keys_raises_without_sanitize_keys():
    # OPT_NON_STR_KEYS does not cover tuple keys (e.g. distributed's digest metrics)
    with pytest.raises(TypeError, match="Dict key must"):
        json_dumps({("a", "b"): "foo"})


def test_serialized_tuple_dict_keys_with_sanitize_keys():
    assert json_dumps({("a", "b"): "foo", "nested": {("c",): 1}}, sanitize_keys=True) == json_dumps(
        {
            "('a', 'b')": "foo",
            "nested": {"('c',)": 1},
        }
    )


def test_serialized_constraint_floats():
    # test extension of ENCODERS_BY_TYPE used in pydantic_encoder

    json_dumps({"value": 1.0})

    # TypeError: Type is not JSON serializable: ProgressPercent
    json_dumps({"value": TypeAdapter(ConstrainedFloat).validate_python(1.0)})


def _expected_json_dumps(obj: Any, default=pydantic_encoder, **json_dumps_kwargs):
    if "indent" not in json_dumps_kwargs:
        json_dumps_kwargs.setdefault(
            "separators",
            SeparatorTuple(item_separator=",", key_separator=":"),  # compact separators
        )
    return json.dumps(obj, default=default, **json_dumps_kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({}, id="no-kw"),
        pytest.param({"sort_keys": True}, id="sort_keys-kw"),
        pytest.param(
            {"separators": (",", ":")}, id="default_separators-kw"
        ),  # NOTE: e.g. engineio.packet has `self.json.dumps(self.data, separators=(',', ':'))`
        pytest.param({"indent": 2}, id="indent-kw"),  # NOTE: only one-to-one with indent=2
    ],
)
def test_compatibility_with_json_interface(fake_data_dict: dict[str, Any], kwargs: dict[str, Any]):
    meteorjson_dump = JsonNamespace.dumps(fake_data_dict, **kwargs)
    json_dump = _expected_json_dumps(fake_data_dict, **kwargs)

    # NOTE: cannot compare dumps directly because meteorjson compacts it more
    assert json_loads(meteorjson_dump) == json_loads(json_dump)


def test_serialized_model_with_urls(faker: Faker):
    # See: https://github.com/ITISFoundation/osparc-simcore/pull/6852
    class M(BaseModel):
        any_http_url: AnyHttpUrl
        any_url: AnyUrl
        http_url: HttpUrl

    obj = M(
        any_http_url=faker.url(),
        any_url=faker.url(),
        http_url=faker.url(),
    )
    json_dumps(obj)


def test_json_dumps_with_representation_encoder():
    class CustomObject:
        def __str__(self):
            return "CustomObjectRepresentation"

    class SomeModel(BaseModel):
        x: int

    obj = {
        "custom": CustomObject(),
        "some": SomeModel(x=42),
    }

    # Using representation_encoder as the default encoder
    result = json_dumps(obj, default=representation_encoder, indent=1)

    assert result == '{\n  "custom": "CustomObjectRepresentation",\n  "some": {\n    "x": 42\n  }\n}'
