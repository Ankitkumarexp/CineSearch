
import os
import sqlite3
from pathlib import Path

import requests


PROJECT_ROOT = Path(__file__).resolve().parents[2]

_configured_db_path = Path(
    os.environ.get(
        "CINESEARCH_DB_PATH",
        str(PROJECT_ROOT / "database" / "cinesearch.db")
    )
)

DB_PATH = (
    _configured_db_path
    if _configured_db_path.is_absolute()
    else PROJECT_ROOT / _configured_db_path
)

TMDB_API_URL = "https://api.themoviedb.org/3/movie"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"

_poster_cache = {}


def get_db_connection():
    return sqlite3.connect(str(DB_PATH), timeout=10)


def get_movie_poster(movie_id):
    """Return a poster URL using memory, optional SQLite cache, or TMDB."""

    if movie_id in _poster_cache:
        return _poster_cache[movie_id]

    api_key = os.getenv("TMDB_API_KEY")

    try:
        connection = get_db_connection()

        try:
            cached_row = None

            # Read an existing poster cache if the table is available.
            try:
                cached_row = connection.execute(
                    "SELECT poster_url FROM poster_cache WHERE movie_id = ?",
                    (movie_id,)
                ).fetchone()
            except sqlite3.OperationalError:
                pass

            if cached_row:
                _poster_cache[movie_id] = cached_row[0]
                return cached_row[0]

            movie_row = connection.execute(
                "SELECT tmdb_id FROM movie WHERE movie_id = ?",
                (movie_id,)
            ).fetchone()

            tmdb_id = movie_row[0] if movie_row else None

        finally:
            connection.close()

    except sqlite3.Error as error:
        print(f"Poster database lookup failed: {error}")
        return None

    if not tmdb_id or not api_key:
        _poster_cache[movie_id] = None
        return None

    try:
        response = requests.get(
            f"{TMDB_API_URL}/{tmdb_id}",
            params={"api_key": api_key},
            timeout=10
        )

        response.raise_for_status()
        data = response.json()

        poster_path = data.get("poster_path")

        poster_url = (
            f"{TMDB_IMAGE_BASE}{poster_path}"
            if poster_path else None
        )

        # Keep the result in memory; do not write to SQLite.
        _poster_cache[movie_id] = poster_url

        return poster_url

    except (requests.RequestException, ValueError) as error:
        print(
            f"TMDB poster lookup failed for movie "
            f"{movie_id}: {error}"
        )
        return None
