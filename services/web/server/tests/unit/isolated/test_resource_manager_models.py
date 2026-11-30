"""Session keys whose ``client_session_id`` contains the field separators ``:``/``=``
must decode and round-trip.

Regression for the resource-manager poisoning: a scan-based consumer that raised on such
a key aborted the whole garbage-collection cycle — including the step that would have
removed the key — permanently. Decoding positionally makes every stored key removable.
"""

from uuid import uuid4

import pytest
from models_library.users import UserID
from simcore_service_webserver.resource_manager.models import (
    ALIVE_SUFFIX,
    RESOURCE_SUFFIX,
    UserSession,
)


@pytest.mark.parametrize(
    "client_session_id",
    [
        pytest.param(str(uuid4()), id="uuid"),
        pytest.param("*", id="all-tabs-wildcard"),
        pytest.param("a:b", id="colon-injected"),
        pytest.param("a=b=c", id="equals-injected"),
        pytest.param("a::b=x", id="double-separator-injected"),
    ],
)
def test_session_key_round_trips_for_any_client_session_id(client_session_id: str):
    session = UserSession(user_id=UserID(42), client_session_id=client_session_id)

    resources_key = session.to_redis_hash_key()
    alive_key = f"{resources_key}:{ALIVE_SUFFIX}"

    assert UserSession.from_redis_hash_key(resources_key) == session
    assert UserSession.from_redis_hash_key(f"{resources_key}:{RESOURCE_SUFFIX}") == session
    assert UserSession.from_redis_hash_key(alive_key) == session


@pytest.mark.parametrize("suffix", [f":{RESOURCE_SUFFIX}", f":{ALIVE_SUFFIX}"])
def test_colon_poisoned_key_rebuilds_byte_for_byte(suffix: str):
    # what garbage-collection must reproduce to remove the key it scans
    key = f"user_id=42:client_session_id=a:b{suffix}"
    session = UserSession.from_redis_hash_key(key)
    assert f"{session.to_redis_hash_key()}{suffix}" == key


@pytest.mark.parametrize(
    "malformed_key",
    [
        pytest.param("client_session_id=x:user_id=42:resources", id="fields-swapped"),
        pytest.param("garbage-without-any-field", id="no-fields"),
    ],
)
def test_malformed_key_without_field_names_raises(malformed_key: str):
    with pytest.raises(ValueError, match="unexpected resource key fields"):
        UserSession.from_redis_hash_key(malformed_key)
