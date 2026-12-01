"""Rating API routes with indexed summaries and protected community writes."""

import sqlite3
import time

from flask import Blueprint, jsonify, request

from services.search_service import get_movie_by_id, get_connection

rating_bp = Blueprint("ratings", __name__)



@rating_bp.route("/api/movies/<int:movie_id>/ratings", methods=["GET"])
def movie_ratings(movie_id):
    movie = get_movie_by_id(movie_id)
    if movie is None:
        return jsonify({"error": "Movie not found"}), 404

    user_id = request.args.get("user_id", type=int)
    include_ratings = request.args.get("include_ratings", "0").strip().lower() in {
        "1", "true", "yes"
    }

    connection = get_connection()
    try:
        # MovieLens summary is precomputed in movie_stats.
        stats = connection.execute(
            """
            SELECT rating_count, average_rating
            FROM movie_stats
            WHERE movie_id = ?
            """,
            (movie_id,),
        ).fetchone()

        movielens_total = int(stats["rating_count"]) if stats else 0
        movielens_average = (
            float(stats["average_rating"])
            if stats and stats["rating_count"] > 0
            else None
        )

        # Community ratings are stored separately in rating.
        community_row = connection.execute(
            """
            SELECT COUNT(*) AS total, AVG(rating) AS average
            FROM rating
            WHERE movie_id = ? AND rating_source = 'community'
            """,
            (movie_id,),
        ).fetchone()

        community_total = int(community_row["total"])
        community_average = (
            float(community_row["average"])
            if community_row["average"] is not None
            else None
        )

        your_rating = None
        if user_id is not None:
            row = connection.execute(
                """
                SELECT rating
                FROM rating
                WHERE movie_id = ?
                  AND user_id = ?
                  AND rating_source = 'community'
                LIMIT 1
                """,
                (movie_id, user_id),
            ).fetchone()

            if row is not None:
                your_rating = float(row["rating"])

        ratings = []
        if include_ratings:
            ratings = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT user_id, rating, rating_source
                    FROM rating
                    WHERE movie_id = ?
                    ORDER BY user_id
                    """,
                    (movie_id,),
                ).fetchall()
            ]

        return jsonify({
            "movie_id": movie_id,
            "movie_title": movie["title"],
            "average_rating": (
                round(movielens_average, 2)
                if movielens_average is not None else None
            ),
            "total_ratings": movielens_total,
            "movielens_average": (
                round(movielens_average, 2)
                if movielens_average is not None else None
            ),
            "movielens_total": movielens_total,
            "community_average": (
                round(community_average, 2)
                if community_average is not None else None
            ),
            "community_total": community_total,
            "your_rating": your_rating,
            "ratings": ratings,
        }), 200

    except sqlite3.Error:
        return jsonify({"error": "Could not retrieve movie ratings"}), 500

    finally:
        connection.close()


@rating_bp.route("/api/movies/<int:movie_id>/ratings", methods=["POST"])
def submit_movie_rating(movie_id):
    movie = get_movie_by_id(movie_id)
    if movie is None:
        return jsonify({"error": "Movie not found"}), 404

    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")
    rating = data.get("rating")

    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return jsonify({"error": "Valid user_id is required"}), 400
    if isinstance(rating, bool) or not isinstance(rating, (int, float)) or not 0.5 <= rating <= 5.0:
        return jsonify({"error": "Rating must be between 0.5 and 5.0"}), 400

    connection = get_connection()
    try:
        # Serialize check-and-write so a MovieLens row cannot be reclassified.
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "INSERT OR IGNORE INTO app_user (user_id) VALUES (?)", (user_id,)
        )
        existing = connection.execute(
            "SELECT rating_source FROM rating WHERE user_id = ? AND movie_id = ?",
            (user_id, movie_id),
        ).fetchone()

        if existing and existing["rating_source"] == "movielens":
            connection.rollback()
            return jsonify({
                "error": "This user already has a MovieLens rating for this movie; it cannot be overwritten."
            }), 409

        if existing:
            connection.execute(
                """UPDATE rating SET rating = ?, timestamp = ?, rating_source = 'community'
                   WHERE user_id = ? AND movie_id = ? AND rating_source = 'community'""",
                (float(rating), int(time.time()), user_id, movie_id),
            )
        else:
            connection.execute(
                """INSERT INTO rating (user_id, movie_id, rating, timestamp, rating_source)
                   VALUES (?, ?, ?, ?, 'community')""",
                (user_id, movie_id, float(rating), int(time.time())),
            )

        connection.commit()
        return jsonify({
            "message": "Movie rating saved successfully",
            "user_id": user_id,
            "movie_id": movie_id,
            "movie_title": movie["title"],
            "rating": float(rating),
        }), 201
    except sqlite3.Error:
        connection.rollback()
        return jsonify({"error": "Could not save movie rating"}), 500
    finally:
        connection.close()
