"""Reusable validators

    Example:

    from pydantic import BaseModel, validator
    from models_library.utils.common_validators import empty_str_to_none_pre_validator

    class MyModel(BaseModel):
       thumbnail: str | None

       _empty_is_none = validator("thumbnail", mode="before")(
           empty_str_to_none_pre_validator
       )

SEE https://docs.pydantic.dev/usage/validators/#reuse-validators
"""

import enum
import functools
import operator
from datetime import UTC, datetime
from typing import Any, Final

from common_library.json_serialization import json_loads
from meteorjson import JSONDecodeError
from pydantic import BaseModel, BeforeValidator
from pydantic.alias_generators import to_camel

WILDCARD_CHARS: Final[list[str]] = ["*", "?"]
MIN_NON_WILDCARD_CHARS: Final[int] = 3

_NULL_NONE: Final[set[str]] = {"null", "none"}


def trim_string_before(max_length: int) -> BeforeValidator:
    def _trim(value: str):
        if isinstance(value, str):
            return value[:max_length]
        return value

    return BeforeValidator(_trim)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def empty_str_to_none_pre_validator(value: Any):
    if isinstance(value, str) and value.strip() == "":
        return None
    return value


def none_to_empty_str_pre_validator(value: Any):
    if value is None:
        return ""
    return value


def none_to_empty_list_pre_validator(value: Any):
    if value is None:
        return []
    return value


def parse_json_pre_validator(value: Any):
    if isinstance(value, str):
        try:
            return json_loads(value)
        except JSONDecodeError as err:
            msg = f"Invalid JSON {value=}: {err}"
            raise ValueError(msg) from err
    return value


def create_enums_pre_validator(enum_cls: type[enum.Enum]):
    """Enables parsing enums from equivalent enums

    SEE test__pydantic_models_and_enumps.py for more details
    """

    def _validator(value: Any):
        if value and not isinstance(value, enum_cls) and isinstance(value, enum.Enum):
            return value.value
        return value

    return _validator


def ensure_unique_list_values_validator(list_data: list) -> list:
    if len(list_data) != len(set(list_data)):
        msg = f"List values must be unique, provided: {list_data}"
        raise ValueError(msg)
    return list_data


def ensure_unique_dict_values_validator(dict_data: dict) -> dict:
    if len(dict_data) != len(set(dict_data.values())):
        msg = f"Dictionary values must be unique, provided: {dict_data}"
        raise ValueError(msg)
    return dict_data


def null_or_none_str_to_none_validator(value: Any):
    if isinstance(value, str) and value.lower() in _NULL_NONE:
        return None
    return value


def create__check_only_one_is_set__root_validator(
    mutually_exclusive_field_names: list[str],
):
    """Ensure exactly one and only one of the alternatives is set

    NOTE: a field is considered here `unset` when it is `not None`. When None
    is used to indicate something else, please do not use this validator.

    This is useful when you want to give the client alternative
    ways to set the same thing e.g. set the user by email or id or username
    and each of those has a different field

    NOTE: Alternatevely, the previous example can also be solved using a
    single field as `user: Email | UserID | UserName`

    SEE test_uid_or_email_are_set for more details
    """

    def _validator(self: BaseModel):
        assert set(mutually_exclusive_field_names).issubset(  # nosec
            self.__class__.model_fields
        ), f"Invalid {mutually_exclusive_field_names=} passed in the factory arguments"

        got = {field_name: getattr(self, field_name) for field_name in mutually_exclusive_field_names}

        if not functools.reduce(operator.xor, (v is not None for v in got.values())):
            msg = f"Either {' or '.join(got.keys())} must be set, but not both. Got {got}"
            raise ValueError(msg)

        return self

    return _validator


def to_camel_recursive(data: dict[str, Any]) -> dict[str, Any]:
    """Recursively convert dictionary keys to camelCase"""
    if not isinstance(data, dict):
        return data  # Return as-is if it's not a dictionary

    new_dict = {}
    for key, value in data.items():
        new_key = to_camel(key)  # Convert key to camelCase
        if isinstance(value, dict):
            new_dict[new_key] = to_camel_recursive(value)  # Recursive call for dicts
        else:
            new_dict[new_key] = value
    return new_dict


def ensure_pattern_has_enough_characters_before(  # pylint: disable=dangerous-default-value
    min_non_wildcard_chars: int = MIN_NON_WILDCARD_CHARS,
    wildcard_chars: list[str] | None = WILDCARD_CHARS,
) -> BeforeValidator:
    def _validator(value):
        assert wildcard_chars  # nosec

        non_wildcard_chars = len([c for c in value if c not in wildcard_chars])

        if non_wildcard_chars < min_non_wildcard_chars:
            msg = (
                f"Pattern '{value}' must contain at least {min_non_wildcard_chars} "
                f"non-wildcard characters, got {non_wildcard_chars}"
            )
            raise ValueError(msg)
        return value

    return BeforeValidator(_validator)
