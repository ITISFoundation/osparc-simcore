from typing import TypeAlias

from pydantic import Field, StrictBool, StrictFloat, StrictInt

from ..projects import ProjectID
from ._base import InputSchema, OutputSchema

# Limits metadata values
MetaValueType: TypeAlias = StrictBool | StrictInt | StrictFloat | str
MetadataDict: TypeAlias = dict[str, MetaValueType]


class ProjectMetadataGet(OutputSchema):
    project_uuid: ProjectID
    custom: MetadataDict = Field(
        default_factory=dict,
        description=(
            "Custom key-value map. The keys job_name, group_id and group_name are reserved: the"
            " API server sets them for the project backing a job it launches, and the values a"
            " user sets for them are ignored."
        ),
    )


class ProjectMetadataUpdate(InputSchema):
    custom: MetadataDict
