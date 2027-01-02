from pathlib import Path

from app_core.project import load_project

project = load_project(Path(__file__).resolve().parent.parent)

FLASK_PORT = project.config["flask_port"]
SPYGLASS_HOST = project.config["spyglass_host"]
DB_PATH = project.data_dir / "findmy.db"
MIGRATIONS = project.root / "migrations"
SESSION_DIR = project.root / ".icloud_session"
"""Apple's session cookies and the tracker keys."""

HOME_LATITUDE = float(project.secret("HOME_LATITUDE"))
HOME_LONGITUDE = float(project.secret("HOME_LONGITUDE"))
ICLOUD_USERNAME = project.secret("ICLOUD_USERNAME")
ICLOUD_PASSWORD = project.secret("ICLOUD_PASSWORD")
API_WRITE_TOKEN = project.secret("API_WRITE_TOKEN")
GOOGLE_MAPS_API_KEY = project.secret("GOOGLE_MAPS_API_KEY")
