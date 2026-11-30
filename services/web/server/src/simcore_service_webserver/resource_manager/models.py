from typing import Final, Self, TypedDict

from models_library.basic_types import UUIDStr
from models_library.users import UserID
from pydantic import BaseModel, ConfigDict
from pydantic.config import JsonDict

ALIVE_SUFFIX: Final[str] = "alive"  # points to a string type
RESOURCE_SUFFIX: Final[str] = "resources"  # points to a hash (like a dict) type
type RedisHashKey = str


class UserSession(BaseModel):
    """Parts of the key used in redis for a user-session"""

    user_id: UserID
    client_session_id: str

    def to_redis_hash_key(self) -> RedisHashKey:
        return ":".join(f"{k}={v}" for k, v in self.model_dump().items())

    @classmethod
    def from_redis_hash_key(cls, hash_key: RedisHashKey) -> Self:
        """Parses positional key fields so any ``client_session_id`` round-trips.

        The key has a fixed shape ``user_id=<id>:client_session_id=<id>[:suffix]`` and
        only ``client_session_id`` can contain the field separators ``:``/``=``. Parsing it
        positionally (first separator of each field) makes decode tolerant to such values and
        ``to_redis_hash_key`` reproduces the original key byte-for-byte, so scan-based
        consumers never raise and the garbage-collector can remove keys built from
        unvalidated client session ids written before ingress validation existed.
        """
        tmp_key = hash_key
        for suffix in (f":{RESOURCE_SUFFIX}", f":{ALIVE_SUFFIX}"):
            if tmp_key.endswith(suffix):
                tmp_key = tmp_key[: -len(suffix)]
                break
        user_id_field, _, client_session_field = tmp_key.partition(":")
        user_id_name, _, user_id_value = user_id_field.partition("=")
        client_session_name, _, client_session_value = client_session_field.partition("=")
        if user_id_name != "user_id" or client_session_name != "client_session_id":
            msg = f"unexpected resource key fields in {hash_key!r}"
            raise ValueError(msg)
        return cls.model_validate(
            {"user_id": user_id_value, "client_session_id": client_session_value},
            strict=False,
        )

    @staticmethod
    def _update_json_schema_extra(schema: JsonDict) -> None:
        schema.update(
            {
                "examples": [
                    {
                        "user_id": 7,
                        "client_session_id": "c7fc4985-f96a-4be3-a8ed-5a43b1aa15e2",
                    },
                    {
                        "user_id": 666,
                        "client_session_id": "*",
                    },
                ]
            }
        )

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra=_update_json_schema_extra,
    )


class ResourcesDict(TypedDict, total=False):
    """Field-value pairs of {user_id}:{client_session_id}:resources key"""

    project_id: UUIDStr
    socket_id: str


type AliveSessions = list[UserSession]
type DeadSessions = list[UserSession]
