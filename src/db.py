import sqlite3
from contextlib import AbstractContextManager

from app_core.db import connection

from src.config import DB_PATH


def db_connection() -> AbstractContextManager[sqlite3.Connection]:
    return connection(DB_PATH)
