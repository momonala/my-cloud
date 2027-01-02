from flask import Blueprint
from flask import jsonify
from flask import redirect
from flask import render_template
from flask import url_for
from flask.typing import ResponseReturnValue

from src.google_tiles import offered_map_types

pages = Blueprint("pages", __name__)


@pages.get("/")
def home() -> ResponseReturnValue:
    return redirect(url_for("pages.find_my"))


@pages.get("/dashboard")
def legacy_dashboard() -> ResponseReturnValue:
    """Where the dashboard used to live, kept for bookmarks and external links."""
    return redirect(url_for("pages.find_my"), code=301)


@pages.get("/findmy")
def find_my() -> str:
    return render_template("dashboard.html")


@pages.get("/api/config")
def get_config() -> ResponseReturnValue:
    return jsonify({"google_map_types": offered_map_types()})
