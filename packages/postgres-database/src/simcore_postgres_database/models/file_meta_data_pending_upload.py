import sqlalchemy as sa

from ._common import RefActions
from .base import metadata

file_meta_data_pending_upload = sa.Table(
    "file_meta_data_pending_upload",
    metadata,
    sa.Column(
        "file_id",
        sa.String(),
        sa.ForeignKey(
            "file_meta_data.file_id",
            name="fk_file_meta_data_pending_upload_file_id_file_meta_data",
            onupdate=RefActions.CASCADE,
            ondelete=RefActions.CASCADE,
        ),
        primary_key=True,
    ),
    sa.Column(
        "upload_id",
        sa.String(),
        nullable=True,
        doc="if filled, contains the uploadId for the pending S3 multipart file upload",
    ),
    sa.Column(
        "expires_at",
        sa.DateTime(timezone=True),
        nullable=False,
        index=True,
        doc="Timestamp after which the pending upload is cleaned up",
    ),
    sa.Column(
        "sha256_checksum",
        sa.String(),
        nullable=True,
        server_default=sa.null(),
        doc="SHA256 checksum of the pending upload content",
    ),
)
