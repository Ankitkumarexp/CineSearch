"""CineSearch catalogue search service.

This module keeps the existing public helpers used by the Flask routes while
adding title + genre search, server-side filtering, pagination, and fast rating
lookups from the precomputed movie_stats table when it is available.

Important performance rule: never aggregate the complete MovieLens rating table
inside a normal search request. If movie_stats is absent, rating summaries are
read only when rating.movie_id already has an index; otherwise search proceeds
without card ratings rather than performing a full-table scan on every query.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

from search.preprocessing import tokenize
from search.inverted_index import InvertedIndex
from search.trie import PrefixTrie

try:
    from search.topk import get_top_k
except Exception:  # pragma: no cover - fallback for an incomplete local checkout
    get_top_k = None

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
SERVICE_VERSION = "2.2.0"
PAGE_SIZE_DEFAULT = 24
PAGE_SIZE_MAX = 100
_SQLITE_BATCH_SIZE = 800


def get_connection() -> sqlite3.Connection:
    """Open a short-lived SQLite connection with a bounded lock wait."""
    connection = sqlite3.connect(str(DB_PATH), timeout=8)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 8000")
    return connection


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    if not _table_exists(connection, table_name):
        return set()
    return {str(row["name"]) for row in connection.execute(f'PRAGMA table_info("{table_name}")')}


def _has_movie_id_index(connection: sqlite3.Connection, table_name: str = "rating") -> bool:
    """Return true only when a usable index starts with movie_id."""
    if not _table_exists(connection, table_name):
        return False
    for index in connection.execute(f'PRAGMA index_list("{table_name}")').fetchall():
        index_name = str(index["name"]).replace('"', '""')
        columns = [
            str(row["name"])
            for row in connection.execute(f'PRAGMA index_info("{index_name}")').fetchall()
        ]
        if columns and columns[0] == "movie_id":
            return True
    return False


def load_movies() -> list[dict[str, Any]]:
    """Load movie metadata once; include TMDB IDs when the schema has them."""
    connection = get_connection()
    try:
        movie_columns = _table_columns(connection, "movie")
        if not movie_columns:
            raise RuntimeError(f"Movie table was not found in {DB_PATH}")

        id_column = "movie_id" if "movie_id" in movie_columns else "id"
        title_column = "title" if "title" in movie_columns else None
        if not title_column:
            raise RuntimeError("The movie table does not contain a title column")

        select_fields = [f'm."{id_column}" AS movie_id', f'm."{title_column}" AS title']
        select_fields.append('m."release_year" AS release_year' if "release_year" in movie_columns else "NULL AS release_year")
        select_fields.append('m."tmdb_id" AS tmdb_id' if "tmdb_id" in movie_columns else "NULL AS tmdb_id")
        select_fields.append('m."imdb_id" AS imdb_id' if "imdb_id" in movie_columns else "NULL AS imdb_id")

        has_genre_tables = (
            _table_exists(connection, "movie_genre")
            and _table_exists(connection, "genre")
            and "movie_id" in _table_columns(connection, "movie_genre")
            and "genre_id" in _table_columns(connection, "movie_genre")
            and "genre_name" in _table_columns(connection, "genre")
        )
        stats_columns = _table_columns(connection, "movie_stats")
        has_stats = "movie_id" in stats_columns
        stats_avg = next((name for name in ("average_rating", "avg_rating", "mean_rating") if name in stats_columns), None)
        stats_count = next((name for name in ("rating_count", "num_ratings", "total_ratings", "count") if name in stats_columns), None)
        if has_stats and stats_avg and stats_count:
            select_fields.extend([
                f'ms."{stats_avg}" AS catalogue_average_rating',
                f'ms."{stats_count}" AS catalogue_rating_count',
            ])
            stats_join = f'LEFT JOIN movie_stats AS ms ON m."{id_column}" = ms.movie_id'
        else:
            select_fields.extend(["NULL AS catalogue_average_rating", "0 AS catalogue_rating_count"])
            stats_join = ""

        if has_genre_tables:
            sql = f"""
                SELECT {', '.join(select_fields)},
                       GROUP_CONCAT(g.genre_name, '|') AS genres
                FROM movie AS m
                LEFT JOIN movie_genre AS mg ON m."{id_column}" = mg.movie_id
                LEFT JOIN genre AS g ON mg.genre_id = g.genre_id
                {stats_join}
                GROUP BY m."{id_column}"
                ORDER BY m."{id_column}"
            """
        else:
            sql = f"""
                SELECT {', '.join(select_fields)}, NULL AS genres
                FROM movie AS m
                {stats_join}
                ORDER BY m."{id_column}"
            """

        rows = connection.execute(sql).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            genre_list = [part.strip() for part in (row["genres"] or "").split("|") if part.strip()]
            result.append({
                "id": row["movie_id"],
                "title": row["title"] or "Untitled movie",
                "year": row["release_year"],
                "release_year": row["release_year"],
                "tmdb_id": row["tmdb_id"],
                "imdb_id": row["imdb_id"],
                "catalogue_average_rating": float(row["catalogue_average_rating"]) if row["catalogue_average_rating"] is not None else None,
                "catalogue_rating_count": int(row["catalogue_rating_count"] or 0),
                "genre": genre_list,
                "genres": genre_list,
            })
        return result
    finally:
        connection.close()


# Search data is loaded only when a search-related function is called.
movies = []
movie_lookup = {}
_title_popularity = {}
movie_index = None
movie_trie = None

_search_data_loaded = False
_search_data_lock = threading.Lock()


def ensure_search_data_loaded():
    global movies, movie_lookup, _title_popularity
    global movie_index, movie_trie, _search_data_loaded

    if _search_data_loaded:
        return

    with _search_data_lock:
        if _search_data_loaded:
            return

        loaded_movies = load_movies()
        loaded_lookup = {
            movie["id"]: movie for movie in loaded_movies
        }

        popularity = {}
        index = InvertedIndex()
        trie = PrefixTrie()

        for movie in loaded_movies:
            title = str(movie.get("title") or "")
            score = (
                int(movie.get("catalogue_rating_count") or 0),
                float(movie.get("catalogue_average_rating") or 0.0),
            )

            if score > popularity.get(title, (-1, -1.0)):
                popularity[title] = score

            genre_text = " ".join(movie.get("genres", []))
            index.add_document(movie["id"], f"{title} {genre_text}")

            if title:
                trie.insert(title)

        movies = loaded_movies
        movie_lookup = loaded_lookup
        _title_popularity = popularity
        movie_index = index
        movie_trie = trie
        _search_data_loaded = True


def _normalise_genre(value: Any) -> str:
    text = " ".join(str(value or "").casefold().replace("-", " ").split())
    aliases = {
        "science fiction": "sci fi",
        "sci fi": "sci fi",
        "film noir": "film noir",
        "noir": "film noir",
    }
    return aliases.get(text, text)


def _movie_matches_genre(movie: dict[str, Any], wanted: str) -> bool:
    wanted_key = _normalise_genre(wanted)
    if not wanted_key:
        return True
    genres = movie.get("genres", movie.get("genre", [])) or []
    if isinstance(genres, str):
        genres = [item.strip() for item in genres.replace("|", ",").split(",") if item.strip()]
    return any(_normalise_genre(item) == wanted_key for item in genres)


def get_available_genres() -> list[str]:
    """Return all genres present in the loaded catalogue."""
    ensure_search_data_loaded()
    unique = {
        str(genre).strip()
        for movie in movies
        for genre in (movie.get("genres") or [])
        if str(genre).strip()
    } 
    return sorted(unique, key=str.casefold)


def _chunked(values: list[int], size: int = _SQLITE_BATCH_SIZE):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def get_movie_rating_summaries(movie_ids) -> dict[int, dict[str, Any]]:
    """Return quick card stats using movie_stats or an existing rating index.

    Deliberately does not scan the full MovieLens `rating` table. The previous
    patch aggregated rating rows during every search, which could stall search
    when a 32M-row rating table did not have an index on movie_id.
    """
    try:
        ids = list(dict.fromkeys(int(value) for value in movie_ids if value is not None))
    except (TypeError, ValueError):
        return {}
    if not ids:
        return {}

    connection = get_connection()
    try:
        output: dict[int, dict[str, Any]] = {}
        stats_columns = _table_columns(connection, "movie_stats")
        if "movie_id" in stats_columns:
            avg_col = next((name for name in ("average_rating", "avg_rating", "mean_rating") if name in stats_columns), None)
            count_col = next((name for name in ("rating_count", "num_ratings", "total_ratings", "count") if name in stats_columns), None)
            if avg_col and count_col:
                for batch in _chunked(ids):
                    placeholders = ",".join("?" for _ in batch)
                    rows = connection.execute(
                        f'SELECT movie_id, "{avg_col}" AS average_rating, "{count_col}" AS rating_count '
                        f'FROM movie_stats WHERE movie_id IN ({placeholders})',
                        batch,
                    ).fetchall()
                    for row in rows:
                        output[int(row["movie_id"])] = {
                            "average_rating": round(float(row["average_rating"]), 2) if row["average_rating"] is not None else None,
                            "rating_count": int(row["rating_count"] or 0),
                        }

        # Fill missing stats from rating only when SQLite can seek by movie_id.
        missing_ids = [movie_id for movie_id in ids if movie_id not in output]
        rating_columns = _table_columns(connection, "rating")
        if missing_ids and {"movie_id", "rating"}.issubset(rating_columns) and _has_movie_id_index(connection, "rating"):
            for batch in _chunked(missing_ids):
                placeholders = ",".join("?" for _ in batch)
                rows = connection.execute(
                    f"""SELECT movie_id, AVG(rating) AS average_rating, COUNT(*) AS rating_count
                        FROM rating WHERE movie_id IN ({placeholders}) GROUP BY movie_id""",
                    batch,
                ).fetchall()
                for row in rows:
                    output[int(row["movie_id"])] = {
                        "average_rating": round(float(row["average_rating"]), 2) if row["average_rating"] is not None else None,
                        "rating_count": int(row["rating_count"] or 0),
                    }
        return output
    finally:
        connection.close()


def _rank_ids(score_dict: dict[int, float], count: int) -> list[int]:
    if not score_dict or count <= 0:
        return []
    if get_top_k is not None:
        try:
            return [movie_id for movie_id, _score in get_top_k(score_dict, k=count)]
        except Exception:
            pass
    return [movie_id for movie_id, _score in sorted(score_dict.items(), key=lambda pair: (-pair[1], str(pair[0])))[:count]]


def _canonical_title(value: str) -> str:
    """Move MovieLens trailing articles to the front for title relevance."""
    text = " ".join(str(value or "").casefold().split())
    # MovieLens commonly stores titles as "Matrix, The" or "Matrix, The (1999)".
    match = re.match(r"^(.*?),\s*(the|a|an)(\s*\(\d{4}\))?$", text)
    if match:
        base, article, year = match.groups()
        text = f"{article} {base.strip()}{year or ''}"
    return re.sub(r"\s*\(\d{4}\)$", "", text).strip()


def search_movies_page(
    query: str = "",
    mode: str = "and",
    limit: int = PAGE_SIZE_DEFAULT,
    offset: int = 0,
    genre: str | None = None,
    min_rating: float = 0.0,
) -> dict[str, Any]:
    """Search by title and genre, or browse a genre, with pagination."""
    ensure_search_data_loaded()

    query = str(query or "").strip()
    genre = str(genre or "").strip()
    mode = str(mode or "and").strip().lower()
    mode = mode if mode in ("and", "or") else "and"
    limit = max(1, min(int(limit), PAGE_SIZE_MAX))
    offset = max(0, int(offset))
    min_rating = max(0.0, min(float(min_rating or 0.0), 5.0))

    if not query and not genre:
        return {
            "results": [], "total_results": 0, "limit": limit,
            "offset": offset, "has_more": False,
            "rating_filter_available": True,
        }

    score_dict: dict[int, float] = {}
    if query:
        tokens = tokenize(query)
        if tokens:
            matched = set(movie_index.boolean_or(tokens) if mode == "or" else movie_index.boolean_and(tokens))
            # For multi-word searches, strict AND can be too restrictive. If
            # no full match exists, return useful partial matches instead.
            if not matched and mode == "and" and len(tokens) > 1:
                matched = set(movie_index.boolean_or(tokens))

            query_terms = set(tokens)
            for movie_id in matched:
                movie = movie_lookup.get(movie_id)
                if not movie:
                    continue
                title_text = str(movie.get("title") or "")
                title_terms = set(tokenize(title_text))
                genre_terms = set(tokenize(" ".join(movie.get("genres", []))))
                title_hits = len(query_terms.intersection(title_terms))
                genre_hits = len(query_terms.intersection(genre_terms))
                canonical_title = _canonical_title(title_text)
                canonical_query = _canonical_title(query)
                score = (5.0 * title_hits) + (1.25 * genre_hits)
                # Compare against canonicalized MovieLens titles so "The Matrix"
                # correctly matches the catalogue entry "Matrix, The".
                if canonical_title == canonical_query:
                    score += 20.0
                elif canonical_title.startswith(canonical_query):
                    score += 10.0
                elif canonical_query and canonical_query in canonical_title:
                    score += 5.0
                if query.casefold() in title_text.casefold():
                    score += 2.0
                score_dict[int(movie_id)] = score
            candidate_ids = set(score_dict)
        else:
            folded = query.casefold()
            candidate_ids = {
                int(movie["id"]) for movie in movies
                if folded in str(movie.get("title", "")).casefold()
                or any(folded in str(item).casefold() for item in movie.get("genres", []))
            }
            score_dict = {movie_id: 1.0 for movie_id in candidate_ids}
    else:
        candidate_ids = {int(movie_id) for movie_id in movie_lookup}

    if genre:
        candidate_ids = {
            movie_id for movie_id in candidate_ids
            if _movie_matches_genre(movie_lookup[movie_id], genre)
        }

    rating_filter_available = True
    summaries: dict[int, dict[str, Any]] = {}
    if min_rating > 0:
        summaries = get_movie_rating_summaries(candidate_ids)
        if not summaries:
            rating_filter_available = False
        else:
            candidate_ids = {
                movie_id for movie_id in candidate_ids
                if (summaries.get(movie_id, {}).get("average_rating") is not None
                    and summaries[movie_id]["average_rating"] >= min_rating)
            }

    total_results = len(candidate_ids)

    if query:
        # Use the project's Top-K implementation for deterministic ranked pages.
        ordered_ids = _rank_ids(
            {movie_id: score_dict.get(movie_id, 0.0) for movie_id in candidate_ids},
            offset + limit,
        )
        page_ids = ordered_ids[offset:offset + limit]
    else:
        ordered_ids = sorted(
            candidate_ids,
            key=lambda movie_id: str(movie_lookup[movie_id].get("title", "")).casefold(),
        )
        page_ids = ordered_ids[offset:offset + limit]

    if not summaries:
        summaries = get_movie_rating_summaries(page_ids)

    results: list[dict[str, Any]] = []
    for movie_id in page_ids:
        item = dict(movie_lookup[movie_id])
        # Catalogue stats are internal ranking metadata; preserve the existing
        # public search-result shape and expose the established rating fields below.
        item.pop("catalogue_average_rating", None)
        item.pop("catalogue_rating_count", None)
        rating = summaries.get(movie_id, {})
        item["rating"] = rating.get("average_rating")
        item["average_rating"] = rating.get("average_rating")
        item["rating_count"] = rating.get("rating_count", 0)
        results.append(item)

    return {
        "results": results,
        "total_results": total_results,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(results) < total_results,
        "rating_filter_available": rating_filter_available,
    }


def search_movies(query: str, mode: str = "and", limit: int = PAGE_SIZE_DEFAULT):
    """Backward-compatible helper used by any older project modules."""
    return search_movies_page(query=query, mode=mode, limit=limit)["results"]


def autocomplete_movies(query: str, limit: int = 6):
    ensure_search_data_loaded()

    query = str(query or "").strip()
    if not query:
        return []
    safe_limit = max(1, min(int(limit), 20))
    # Retrieve the complete prefix bucket before ranking; the old implementation
    # returned the first inserted titles, which made suggestions depend on DB order.
    candidates = movie_trie.search_prefix(query, limit=None)
    ranked = sorted(
        candidates,
        key=lambda title: (
            -_title_popularity.get(title, (0, 0.0))[0],
            -_title_popularity.get(title, (0, 0.0))[1],
            title.casefold(),
        ),
    )
    return ranked[:safe_limit]


def get_movie_by_id(movie_id: int):
    ensure_search_data_loaded()

    try:
        return movie_lookup.get(int(movie_id))
    except (TypeError, ValueError):
        return None


def get_movie_ratings(movie_id: int):
    """Preserve the existing detail-level ratings helper contract."""
    connection = get_connection()
    try:
        columns = _table_columns(connection, "rating")
        if not {"movie_id", "user_id", "rating"}.issubset(columns):
            return []
        selected = ["user_id", "rating"]
        if "rating_source" in columns:
            selected.append("rating_source")
        rows = connection.execute(
            f"SELECT {', '.join(selected)} FROM rating WHERE movie_id = ? ORDER BY user_id",
            (int(movie_id),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()

def get_search_service_meta() -> dict[str, Any]:
    ensure_search_data_loaded()

    connection = get_connection()
    try:
        stats_columns = _table_columns(connection, "movie_stats")
        stats_ready = (
            "movie_id" in stats_columns
            and any(name in stats_columns for name in ("average_rating", "avg_rating", "mean_rating"))
            and any(name in stats_columns for name in ("rating_count", "num_ratings", "total_ratings", "count"))
        )
        rating_ready = (
            {"movie_id", "rating"}.issubset(_table_columns(connection, "rating"))
            and _has_movie_id_index(connection, "rating")
        )
    finally:
        connection.close()
    return {
        "service_version": SERVICE_VERSION,
        "movie_count": len(movies),
        "genre_count": len(get_available_genres()),
        "genre_search": True,
        "pagination": True,
        "rating_stats_available": bool(stats_ready or rating_ready),
    }
