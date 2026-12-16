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
_PRUNE_BODY_SHAPE = "an optional 'mark' key of " + ", ".join(repr(str(mark)) for mark in Mark)
_FLAG_VALUES = {"1": True, "true": True, "yes": True, "0": False, "false": False, "no": False}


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
        year=_int("year"),
        in_icloud=_flag("in_icloud"),
        backed_up=_flag("backed_up"),
        is_favorite=_flag("favorite"),
        has_location=_flag("located"),
        mark=mark,
        min_bytes=_int("min_bytes"),
        min_duration=_number("min_duration"),
        max_duration=_number("max_duration"),
        sort=sort,
    )


def parse_mark_payload() -> Mark | None:
    """The mark from a PUT body, or None to clear it.

    Raises:
        HTTPException: 400 if the body is not an object carrying a valid mark.
    """
    body = json_object_body(_MARK_BODY_SHAPE)
    if "mark" not in body:
        abort(400, description=f"Body must carry {_MARK_BODY_SHAPE}.")
    return _mark_or_none(body["mark"], _MARK_BODY_SHAPE)


def parse_prune_payload() -> Mark | None:
    """Which kind of mark a prune carries out: None, for every kind, only from an empty body.

    Raises:
        HTTPException: 400 if a body is present but is not an object with a valid or absent mark.
    """
    if not request.get_data():
        return None
    body = json_object_body(_PRUNE_BODY_SHAPE)
    return _mark_or_none(body.get("mark"), _PRUNE_BODY_SHAPE)


def _mark_or_none(value: object, shape: str) -> Mark | None:
    if value is None:
        return None
    if value not in tuple(Mark):
        abort(400, description=f"Body must carry {shape}.")
    return Mark(value)


def _flag(name: str) -> bool | None:
    """A tri-state query parameter: absent means the filter is not applied."""
    raw = request.args.get(name)
    if not raw:
        return None
    value = _FLAG_VALUES.get(raw.lower())
    if value is None:
        abort(400, description=f"{name} must be true or false, not {raw!r}.")
    return value


def _int(name: str) -> int | None:
    raw = request.args.get(name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        abort(400, description=f"{name} must be a whole number, not {raw!r}.")


def _number(name: str) -> float | None:
    raw = request.args.get(name)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        abort(400, description=f"{name} must be a number, not {raw!r}.")
