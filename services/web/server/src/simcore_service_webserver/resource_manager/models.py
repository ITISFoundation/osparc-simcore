from typing import Final, Self, TypedDict

from models_library.basic_types import UUIDStr
from models_library.users import UserID
from pydantic import BaseModel, ConfigDict
from pydantic.config import JsonDict

ALIVE_SUFFIX: Final[str] = "alive"  # points to a string type
RESOURCE_SUFFIX: Final[str] = "resources"  # points to a hash (like a dict) type
type RedisHashKey = str

_USER_ID_FIELD: Final[str] = "user_id="
_CLIENT_SESSION_ID_FIELD: Final[str] = ":client_session_id="


class UserSession(BaseModel):
    """Parts of the key used in redis for a user-session"""

    user_id: UserID
    client_session_id: str

    def to_redis_hash_key(self) -> RedisHashKey:
        return ":".join(f"{k}={v}" for k, v in self.model_dump().items())

    @classmethod
    def from_redis_hash_key(cls, hash_key: RedisHashKey) -> Self:
        """Decodes ``user_id=<id>:client_session_id=<id>[:resources|:alive]`` keys.

        Splits on the literal field names rather than on every ``:``/``=`` so that a
        stored ``client_session_id`` containing separators (written before ingress
        validation existed) still round-trips byte-for-byte and stays removable by the
        garbage-collector.
        """
        remainder = hash_key
        for suffix in (f":{RESOURCE_SUFFIX}", f":{ALIVE_SUFFIX}"):
            if remainder.endswith(suffix):
                remainder = remainder[: -len(suffix)]
                break
        user_id_part, sep, client_session_id = remainder.partition(_CLIENT_SESSION_ID_FIELD)
        if not sep or not user_id_part.startswith(_USER_ID_FIELD):
            msg = f"unexpected resource key fields in {hash_key!r}"
            raise ValueError(msg)
        return cls.model_validate(
            {
                "user_id": user_id_part.removeprefix(_USER_ID_FIELD),
                "client_session_id": client_session_id,
            }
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
