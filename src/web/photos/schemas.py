"""Request parsing for the photo routes: each returns a value the query layer accepts, or aborts 400."""

from __future__ import annotations

from flask import abort
from flask import request

from src.photos.library import Mark
from src.photos.queries import MARK_FILTERS
from src.photos.queries import SORTS
from src.photos.queries import Filters
from src.web.schemas import json_object_body

_MARK_BODY_SHAPE = "a 'mark' key of " + ", ".join(repr(str(mark)) for mark in Mark) + ", or null to clear"


def parse_filters() -> Filters:
    """Build the gallery's filters from the query string; an absent parameter is not a filter."""
    sort = request.args.get("sort", default="newest")
    if sort not in SORTS:
        abort(400, description=f"Unknown sort {sort!r}; expected one of {sorted(SORTS)}.")

    mark = request.args.get("mark")
    if mark is not None and mark not in MARK_FILTERS:
        abort(400, description=f"Unknown mark {mark!r}; expected one of {list(MARK_FILTERS)}.")

    return Filters(
        album=request.args.get("album") or None,
        item_type=request.args.get("type") or None,
        camera_model=request.args.get("camera") or None,
        year=_number("year", int),
        mark=mark,
        min_bytes=_number("min_bytes", int),
        min_duration=_number("min_duration", float),
        sort=sort,
    )


def parse_mark_payload() -> Mark | None:
    """The mark from a PUT body, or None to clear it."""
    body = json_object_body(_MARK_BODY_SHAPE)
    if "mark" not in body or (body["mark"] is not None and body["mark"] not in tuple(Mark)):
        abort(400, description=f"Body must carry {_MARK_BODY_SHAPE}.")
    return None if body["mark"] is None else Mark(body["mark"])


def _number[T: (int, float)](name: str, kind: type[T]) -> T | None:
    raw = request.args.get(name)
    if not raw:
        return None
    try:
        return kind(raw)
    except ValueError:
        abort(400, description=f"{name} must be a {'whole ' if kind is int else ''}number, not {raw!r}.")
