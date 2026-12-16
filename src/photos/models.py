"""What one iCloud Photos asset is, independent of where it is stored."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel
from pydantic import ConfigDict


class PhotoMetadata(BaseModel):
    """The fields the backup, gallery and prune read, plus everything else Apple reports in `raw`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    filename: str
    source_album: str
    item_type: str
    asset_date: datetime
    duration_seconds: float | None = None
    original_bytes: int | None = None
    live_video_bytes: int | None = None
    raw: dict[str, Any] = {}
