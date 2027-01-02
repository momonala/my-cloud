from app_core.web import create_flask
from flask import Flask

from src.config import project
from src.findmy_routes import findmy
from src.page_routes import pages
from src.tile_routes import tiles


def create_app() -> Flask:
    app = create_flask(project)
    for blueprint in (pages, findmy, tiles):
        app.register_blueprint(blueprint)
    return app
