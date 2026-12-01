"""Flask routes for CineSearch search, genre discovery and history logging."""

from time import perf_counter

from flask import Blueprint, current_app, jsonify, request

from services.search_service import (
    SERVICE_VERSION,
    search_movies_page,
    autocomplete_movies,
    get_available_genres,
    get_search_service_meta,
)
from services.logging_service import add_search_log

search_bp = Blueprint("search", __name__)


@search_bp.route("/api/search", methods=["GET"])
def search():
    started = perf_counter()
    query = request.args.get("q", "").strip()
    mode = request.args.get("mode", "and").strip().lower()
    genre = request.args.get("genre", "").strip()

    try:
        limit = int(request.args.get("limit", 24))
        offset = int(request.args.get("offset", 0))
        min_rating = float(request.args.get("min_rating", 0) or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "limit, offset and min_rating must be numeric"}), 400

    if not 1 <= limit <= 100 or offset < 0:
        return jsonify({"error": "limit must be 1–100 and offset cannot be negative"}), 400
    if mode not in ("and", "or"):
        return jsonify({"error": "mode must be 'and' or 'or'"}), 400
    if not 0 <= min_rating <= 5:
        return jsonify({"error": "min_rating must be between 0 and 5"}), 400

    try:
        page = search_movies_page(
            query=query,
            mode=mode,
            limit=limit,
            offset=offset,
            genre=genre,
            min_rating=min_rating,
        )
        elapsed_ms = round((perf_counter() - started) * 1000, 1)
        current_app.logger.info(
            "CineSearch %s: q=%r genre=%r rows=%d total=%d elapsed=%.1fms",
            SERVICE_VERSION, query, genre, len(page["results"]),
            page["total_results"], elapsed_ms,
        )
        return jsonify({
            "service_version": SERVICE_VERSION,
            "query": query,
            "genre": genre,
            "total_results": page["total_results"],
            "limit": page["limit"],
            "offset": page["offset"],
            "has_more": page["has_more"],
            "rating_filter_available": page["rating_filter_available"],
            "elapsed_ms": elapsed_ms,
            "results": page["results"],
        })
    except Exception as error:
        current_app.logger.exception("CineSearch search request failed")
        return jsonify({
            "error": "Search could not be completed",
            "detail": str(error),
        }), 500


@search_bp.route("/api/genres", methods=["GET"])
def genres():
    return jsonify({
        "service_version": SERVICE_VERSION,
        "genres": get_available_genres(),
    })


@search_bp.route("/api/search/meta", methods=["GET"])
def search_meta():
    return jsonify(get_search_service_meta())


@search_bp.route("/api/autocomplete", methods=["GET"])
def autocomplete():
    query = request.args.get("q", "").strip()
    if len(query) < 2:
        return jsonify({"query": query, "suggestions": [], "total_suggestions": 0})
    suggestions = autocomplete_movies(query, limit=6)
    return jsonify({
        "query": query,
        "suggestions": suggestions,
        "total_suggestions": len(suggestions),
    })


@search_bp.route("/api/search-log", methods=["POST"])
def create_search_log():
    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")
    query = str(data.get("query", "")).strip()

    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return jsonify({"error": "Valid user_id is required"}), 400
    if not query:
        return jsonify({"error": "Search query is required"}), 400

    try:
        log = add_search_log(user_id, query)
        return jsonify({"message": "Search logged successfully", "log": log}), 201
    except Exception as error:
        current_app.logger.exception("Search history write failed")
        return jsonify({"error": "Could not save search history", "detail": str(error)}), 500
