"use strict";

// Override from the browser console or before this script if needed:
// window.CINESEARCH_API = "http://127.0.0.1:5000";
const API = String(
    window.CINESEARCH_API ||
    (["localhost", "127.0.0.1"].includes(window.location.hostname)
        ? "http://127.0.0.1:5000"
        : window.location.origin)
).replace(/\/$/, "");
const USER_ID = 999999;
const PAGE_SIZE = 24;
const REQUEST_TIMEOUT_MS = 15000;
const $ = (id) => document.getElementById(id);

let currentMovies = [];
let currentOffset = 0;
let totalSearchResults = 0;
let hasMoreResults = false;
let searchRequestId = 0;
let activeSearchController = null;
let autocompleteController = null;
let autocompleteTimer = null;
let currentQuery = "";
let currentGenre = "";
let currentMinRating = 0;
let personalizedLoaded = false;

const fallbackGenres = [
  "Action", "Adventure", "Animation", "Children", "Comedy", "Crime",
  "Documentary", "Drama", "Fantasy", "Film-Noir", "Horror", "IMAX",
  "Musical", "Mystery", "Romance", "Sci-Fi", "Thriller", "War", "Western"
];

function safe(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[character]);
}

function genresOf(movie) {
  const value = movie?.genres ?? movie?.genre ?? [];
  if (Array.isArray(value)) return value.map((item) => String(item).trim()).filter(Boolean);
  return String(value).split(/[,|]/).map((item) => item.trim()).filter(Boolean);
}

function ratingOf(movie) {
  const value = movie?.average_rating ?? movie?.rating ?? movie?.vote_average;
  if (value === undefined || value === null || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function formatCount(value) {
  return Number(value || 0).toLocaleString();
}

async function fetchJson(path, options = {}, timeoutMs = REQUEST_TIMEOUT_MS) {
  const controller = options.controller || new AbortController();
  const fetchOptions = { ...options };
  delete fetchOptions.controller;
  fetchOptions.signal = controller.signal;

  let timedOut = false;
  const timer = window.setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);

  try {
    const response = await fetch(`${API}${path}`, fetchOptions);
    const contentType = response.headers.get("content-type") || "";
    let data;
    if (contentType.includes("application/json")) {
      data = await response.json();
    } else {
      const body = await response.text();
      throw new Error(`Expected JSON from ${path}; received ${response.status}. ${body.slice(0, 160)}`);
    }
    if (!response.ok) {
      throw new Error(data?.error || data?.detail || `HTTP ${response.status}`);
    }
    return data;
  } catch (error) {
    if (timedOut) throw new Error(`The backend did not answer within ${Math.round(timeoutMs / 1000)} seconds.`);
    if (error?.name === "AbortError") throw error;
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

function setStatus(message, kind = "normal") {
  const status = $("apiStatus");
  if (!status) return;
  status.textContent = message;
  status.dataset.state = kind;
}

function posterMarkup(movie) {
  const id = Number(movie?.id ?? movie?.movie_id);
  const title = String(movie?.title || "Movie");
  const year = movie?.year ?? movie?.release_year ?? "";
  const fallback = `
    <div class="poster-fallback" hidden>
      <span aria-hidden="true">🎬</span>
      <strong>${safe(title)}</strong>
      <small>${safe(year)}</small>
      <small>Poster unavailable</small>
    </div>`;

  if (!Number.isInteger(id) || id <= 0) {
    return `<div class="movie-poster-wrap">${fallback.replace(' hidden', '')}</div>`;
  }

  return `
    <div class="movie-poster-wrap">
      <img class="movie-poster"
           src="${API}/api/movies/${id}/poster"
           alt="${safe(title)} poster"
           loading="lazy"
           decoding="async"
           onload="this.nextElementSibling.hidden=true;"
           onerror="this.hidden=true; this.nextElementSibling.hidden=false;">
      ${fallback}
    </div>`;
}

function buildSearchUrl(query, genre, offset, minRating) {
  const params = new URLSearchParams({
    limit: String(PAGE_SIZE),
    offset: String(offset),
    mode: "and",
    min_rating: String(minRating || 0)
  });
  if (query) params.set("q", query);
  if (genre) params.set("genre", genre);
  return `/api/search?${params.toString()}`;
}

async function searchMovies(query, genre, offset, minRating, controller) {
  return fetchJson(
    buildSearchUrl(query, genre, offset, minRating),
    { controller },
    REQUEST_TIMEOUT_MS
  );
}

async function loadGenres() {
  const select = $("genreFilter");
  if (!select) return;
  const selected = select.value;
  select.innerHTML = `<option value="">All genres</option>${fallbackGenres.map((g) =>
    `<option value="${safe(g)}">${safe(g)}</option>`
  ).join("")}`;

  try {
    const data = await fetchJson("/api/genres", {}, 7000);
    const genres = Array.isArray(data.genres) ? data.genres : [];
    if (!genres.length) return;
    select.innerHTML = `<option value="">All genres</option>${genres.map((genre) =>
      `<option value="${safe(genre)}">${safe(genre)}</option>`
    ).join("")}`;
    if ([...select.options].some((option) => option.value === selected)) {
      select.value = selected;
    }
  } catch (error) {
    console.warn("Dynamic genre list unavailable; using MovieLens genre options.", error);
  }
}

async function autocomplete(query, controller) {
  const params = new URLSearchParams({ q: query, limit: "6" });
  const data = await fetchJson(`/api/autocomplete?${params.toString()}`, { controller }, 5000);
  return Array.isArray(data.suggestions) ? data.suggestions : [];
}

function renderSuggestions(suggestions) {
  const list = $("suggestions");
  if (!list) return;
  const titles = [...new Set(suggestions.map((item) => typeof item === "string" ? item : item?.title).filter(Boolean))].slice(0, 6);
  list.innerHTML = titles.map((title, index) =>
    `<li tabindex="0" role="option" data-index="${index}">${safe(title)}</li>`
  ).join("");
  list.hidden = titles.length === 0;
}

async function saveSearch(query) {
  return fetchJson("/api/search-log", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: USER_ID, query })
  }, 7000);
}

async function loadHistory() {
  const status = $("historyStatus");
  if (status) status.textContent = "Loading search history...";
  try {
    const data = await fetchJson(`/api/users/${USER_ID}/history`, {}, 7000);
    renderHistory(data.history || []);
    if (status) {
      const total = Number(data.total_searches || 0);
      status.textContent = `${formatCount(total)} saved search${total === 1 ? "" : "es"}`;
    }
  } catch (error) {
    console.warn("History could not be loaded:", error);
    if (status) status.textContent = "Search history is temporarily unavailable.";
  }
}

function renderHistory(history) {
  const list = $("historyList");
  if (!list) return;
  if (!history.length) {
    list.innerHTML = '<div class="history-empty">No recent searches yet. Start exploring movies!</div>';
    return;
  }
  list.innerHTML = history.map((item) => {
    const date = new Date(item.timestamp);
    const formatted = Number.isNaN(date.getTime()) ? "Date unavailable" : date.toLocaleString();
    return `
      <div class="history-item">
        <div>
          <button class="history-query" type="button" data-query="${safe(item.query)}">${safe(item.query)}</button>
          <div class="history-time">${safe(formatted)}</div>
        </div>
        <span class="history-open">Search again →</span>
      </div>`;
  }).join("");
}

async function clearHistory() {
  if (!window.confirm("Are you sure you want to delete your search history?")) return;
  const status = $("historyStatus");
  if (status) status.textContent = "Clearing history...";
  try {
    const data = await fetchJson(`/api/users/${USER_ID}/history`, { method: "DELETE" }, 8000);
    if (status) status.textContent = `History cleared. ${formatCount(data.deleted_count)} searches deleted.`;
    await loadHistory();
  } catch (error) {
    if (status) status.textContent = `Could not clear history: ${error.message}`;
  }
}

function render() {
  const results = $("results");
  if (!results) return;

  const showing = currentMovies.length;
  const count = $("resultCount");
  if (count) {
    count.textContent = totalSearchResults
      ? `Showing ${formatCount(showing)} of ${formatCount(totalSearchResults)} movies`
      : `${formatCount(showing)} movies`;
  }

  const loadMore = $("loadMoreButton");
  if (loadMore) loadMore.hidden = !hasMoreResults;

  if (!showing) {
    const query = $("searchInput")?.value.trim() || "";
    const genre = $("genreFilter")?.value || "";
    results.innerHTML = (query || genre)
      ? '<div class="empty">No matching movies were found. Try a broader title or a different genre.</div>'
      : '<div class="empty">Enter a movie title or choose a genre to explore the catalogue.</div>';
    return;
  }

  results.innerHTML = currentMovies.map((movie) => {
    const rating = ratingOf(movie);
    const tags = genresOf(movie).map((genre) => `<span>${safe(genre)}</span>`).join("");
    const ratingText = rating === null ? "Rating unavailable" : `★ ${rating.toFixed(2)} / 5`;
    const ratingCount = Number(movie.rating_count || 0);
    return `
      <article class="card movie-card" data-movie-id="${Number(movie.id)}" tabindex="0" role="button" aria-label="View ${safe(movie.title)}">
        ${posterMarkup(movie)}
        <div class="movie-card-content">
          <h3>${safe(movie.title || "Untitled movie")}</h3>
          <div class="meta">${safe(movie.year ?? movie.release_year ?? "Year unavailable")}</div>
          <div class="tags">${tags || "<span>Genre unavailable</span>"}</div>
          <div class="rating-text ${rating === null ? "no-rating" : ""}">${ratingText}</div>
          <div class="meta">${ratingCount ? `${formatCount(ratingCount)} ratings` : "Click to view details"}</div>
        </div>
      </article>`;
  }).join("");
}

async function runSearch({ append = false } = {}) {
  const query = $("searchInput")?.value.trim() || "";
  const genre = $("genreFilter")?.value.trim() || "";
  const minRating = Number($("ratingFilter")?.value || 0);

  if (!query && !genre) {
    if (activeSearchController) activeSearchController.abort();
    currentMovies = [];
    currentOffset = 0;
    totalSearchResults = 0;
    hasMoreResults = false;
    render();
    setStatus("Enter a movie title or choose a genre.");
    return;
  }

  if (!append) {
    if (activeSearchController) activeSearchController.abort();
    currentMovies = [];
    currentOffset = 0;
    totalSearchResults = 0;
    hasMoreResults = false;
    currentQuery = query;
    currentGenre = genre;
    currentMinRating = minRating;
  }

  const requestId = ++searchRequestId;
  const controller = new AbortController();
  activeSearchController = controller;
  const offset = append ? currentOffset : 0;
  const button = $("searchButton");
  const loadMore = $("loadMoreButton");

  if (button) {
    button.disabled = true;
    button.dataset.originalText ||= button.textContent.trim();
    button.textContent = "Searching…";
  }
  if (loadMore) {
    loadMore.disabled = true;
    if (append) loadMore.textContent = "Loading…";
  }
  setStatus("Searching the movie catalogue…");
  if (!append) render();

  try {
    const data = await searchMovies(query, genre, offset, minRating, controller);
    if (requestId !== searchRequestId) return;

    const page = Array.isArray(data.results) ? data.results : [];
    currentMovies = append ? currentMovies.concat(page) : page;
    currentOffset = offset + page.length;
    totalSearchResults = Number(data.total_results || 0);
    hasMoreResults = Boolean(data.has_more);
    render();

    const elapsed = Number(data.elapsed_ms);
    const duration = Number.isFinite(elapsed) ? ` (${Math.round(elapsed)} ms)` : "";
    setStatus(`Found ${formatCount(totalSearchResults)} matching movie${totalSearchResults === 1 ? "" : "s"}${duration}.`, "success");

    if (minRating > 0 && data.rating_filter_available === false) {
      setStatus("Search completed, but rating filters need the database movie_stats table or a rating(movie_id) index.", "warning");
    }

    // Search history is intentionally non-blocking: a slow history write must
    // never keep the movie search button in its loading state.
    if (query && !append) {
      saveSearch(query)
        .then(() => loadHistory())
        .catch((error) => console.warn("Search history was not saved:", error));
    }
  } catch (error) {
    if (requestId !== searchRequestId || error?.name === "AbortError") return;
    console.error("CineSearch search failed:", error);
    if (!append) currentMovies = [];
    hasMoreResults = false;
    render();
    setStatus(`Search failed: ${error.message}`, "error");
  } finally {
    if (requestId === searchRequestId) {
      if (button) {
        button.disabled = false;
        button.textContent = button.dataset.originalText || "Search movies";
      }
      if (loadMore) {
        loadMore.disabled = false;
        loadMore.textContent = "Load more movies";
        loadMore.hidden = !hasMoreResults;
      }
      activeSearchController = null;
    }
  }
}

async function getMovieDetails(movieId) {
  return fetchJson(`/api/movies/${movieId}`, {}, 12000).then((data) => data.movie ?? data);
}

async function getMovieRatings(movieId) {
  return fetchJson(`/api/movies/${movieId}/ratings?user_id=${USER_ID}&include_ratings=0`, {}, 12000);
}

async function openMovieDetails(movieId) {
  const modal = $("movieModal");
  const panel = $("movieDetails");
  if (!modal || !panel) return;
  modal.hidden = false;
  panel.innerHTML = '<p>Loading movie details…</p>';

  try {
    const [movie, ratings] = await Promise.all([
      getMovieDetails(movieId),
      getMovieRatings(movieId).catch((error) => {
        console.warn("Movie rating details unavailable:", error);
        return null;
      })
    ]);

    const breakdown = ratings ? `
      <div class="rating-breakdown">
        <p><strong>MovieLens Rating:</strong> ${safe(ratings.movielens_average ?? "Not available")} / 5 (${formatCount(ratings.movielens_total)} ratings)</p>
        <p><strong>Community Rating:</strong> ${safe(ratings.community_average ?? "Not rated")} / 5 (${formatCount(ratings.community_total)} ratings)</p>
        <p><strong>Your Rating:</strong> ${safe(ratings.your_rating ?? "Not rated")}${ratings.your_rating == null ? "" : " / 5"}</p>
      </div>` : '<p class="meta">Rating details are temporarily unavailable.</p>';

    panel.innerHTML = `
      <p class="eyebrow">MOVIE DETAILS</p>
      <h2>${safe(movie.title || "Movie details")}</h2>
      <p>Release year: ${safe(movie.year ?? movie.release_year ?? "Unavailable")}</p>
      <p>Genres: ${genresOf(movie).map(safe).join(", ") || "Unavailable"}</p>
      ${breakdown}
      <div class="user-rating">
        <label for="userMovieRating">Rate this movie (1–5):</label>
        <select id="userMovieRating">
          <option value="5">★★★★★ - 5</option>
          <option value="4">★★★★ - 4</option>
          <option value="3">★★★ - 3</option>
          <option value="2">★★ - 2</option>
          <option value="1">★ - 1</option>
        </select>
        <button id="submitMovieRating" type="button">Submit Rating</button>
        <p id="ratingMessage" aria-live="polite"></p>
      </div>`;

    $("submitMovieRating").addEventListener("click", async () => {
      const button = $("submitMovieRating");
      const message = $("ratingMessage");
      const rating = Number($("userMovieRating").value);
      button.disabled = true;
      message.textContent = "Saving rating…";
      try {
        await fetchJson(`/api/movies/${movieId}/ratings`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ user_id: USER_ID, rating })
        }, 12000);
        message.textContent = "Rating submitted successfully.";
        message.dataset.state = "success";
        await openMovieDetails(movieId);
        await loadPersonalizedRecommendations(true);
      } catch (error) {
        message.textContent = `Could not save rating: ${error.message}`;
        message.dataset.state = "error";
        button.disabled = false;
      }
    });
  } catch (error) {
    console.error("Movie details failed:", error);
    panel.innerHTML = `<p>Unable to load movie details: ${safe(error.message)}</p>`;
  }
}

function renderRecommendations(containerId, movieList, emptyMessage) {
  const container = $(containerId);
  if (!container) return;
  if (!Array.isArray(movieList) || movieList.length === 0) {
    container.innerHTML = `<div class="empty">${safe(emptyMessage)}</div>`;
    return;
  }
  container.innerHTML = movieList.map((movie) => {
    const rating = ratingOf(movie);
    const tags = genresOf(movie).map((genre) => `<span>${safe(genre)}</span>`).join("");
    return `
      <article class="card recommendation-card movie-card" data-movie-id="${Number(movie.id)}" tabindex="0" role="button" aria-label="View ${safe(movie.title)}">
        ${posterMarkup(movie)}
        <div class="movie-card-content">
          <h3>${safe(movie.title || "Untitled movie")}</h3>
          <p class="meta">${safe(movie.release_year ?? movie.year ?? "Year unknown")}</p>
          <div class="tags">${tags}</div>
          <p class="rating-text">${rating === null ? "Rating unavailable" : `★ ${rating.toFixed(2)} / 5`}</p>
          <p class="meta">${formatCount(movie.rating_count || 0)} ratings</p>
        </div>
      </article>`;
  }).join("");
}

async function fetchRecommendations(endpoint) {
  try {
    return await fetchJson(endpoint, {}, 12000);
  } catch (error) {
    console.warn(`Recommendation request failed (${endpoint}):`, error);
    return { recommendations: [] };
  }
}

async function loadPopularRecommendations() {
  const data = await fetchRecommendations("/api/recommendations/popular?limit=6");
  renderRecommendations("popularRecommendations", data.recommendations, "Popular movies are temporarily unavailable.");
}

async function loadGenreRecommendations(genre = "Comedy") {
  const data = await fetchRecommendations(`/api/recommendations/genre/${encodeURIComponent(genre)}?limit=6`);
  renderRecommendations("genreRecommendations", data.recommendations, "Genre recommendations are temporarily unavailable.");
}

async function loadPersonalizedRecommendations(force = false) {
  if (personalizedLoaded && !force) return;
  personalizedLoaded = true;
  const sections = [
    { url: `/api/recommendations/user/${USER_ID}/genre-affinity?limit=5`, id: "genreAffinityRecommendations", empty: "Rate some movies to get genre-based recommendations." },
    { url: `/api/recommendations/user/${USER_ID}/cooccurrence?limit=5`, id: "cooccurrenceRecommendations", empty: "Recommendations based on similar users will appear after you rate movies." },
    { url: `/api/recommendations/user/${USER_ID}/jaccard?limit=5`, id: "jaccardRecommendations", empty: "Rate some movies to discover similar movies using Jaccard similarity." }
  ];
  await Promise.all(sections.map(async (section) => {
    const data = await fetchRecommendations(section.url);
    renderRecommendations(section.id, data.recommendations, section.empty);
  }));
}

function openCardFromEvent(event) {
  const card = event.target.closest("[data-movie-id]");
  if (card) openMovieDetails(Number(card.dataset.movieId));
}

function setupCardClicks() {
  ["results", "popularRecommendations", "genreRecommendations", "genreAffinityRecommendations", "cooccurrenceRecommendations", "jaccardRecommendations"].forEach((id) => {
    const container = $(id);
    if (!container || container.dataset.clickBound === "true") return;
    container.dataset.clickBound = "true";
    container.addEventListener("click", openCardFromEvent);
    container.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      if (!event.target.closest("[data-movie-id]")) return;
      event.preventDefault();
      openCardFromEvent(event);
    });
  });
}

function setupModalControls() {
  $("closeModal")?.addEventListener("click", () => { $("movieModal").hidden = true; });
  $("movieModal")?.addEventListener("click", (event) => {
    if (event.target === $("movieModal")) $("movieModal").hidden = true;
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && $("movieModal")) $("movieModal").hidden = true;
  });
}

function setupSearchControls() {
  $("searchButton")?.addEventListener("click", (event) => {
    event.preventDefault();
    runSearch();
  });

  $("searchInput")?.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      runSearch();
    } else if (event.key === "Escape") {
      $("suggestions").hidden = true;
    }
  });

  $("searchInput")?.addEventListener("input", () => {
    window.clearTimeout(autocompleteTimer);
    if (autocompleteController) autocompleteController.abort();
    const query = $("searchInput").value.trim();
    if (query.length < 2) {
      $("suggestions").hidden = true;
      return;
    }
    autocompleteTimer = window.setTimeout(async () => {
      const controller = new AbortController();
      autocompleteController = controller;
      try {
        const suggestions = await autocomplete(query, controller);
        if ($("searchInput").value.trim() === query) renderSuggestions(suggestions);
      } catch (error) {
        if (error?.name !== "AbortError") console.debug("Autocomplete unavailable:", error);
      }
    }, 300);
  });

  $("suggestions")?.addEventListener("click", (event) => {
    const item = event.target.closest("li");
    if (!item) return;
    $("searchInput").value = item.textContent.trim();
    $("suggestions").hidden = true;
    runSearch();
  });

  $("suggestions")?.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const item = event.target.closest("li");
    if (!item) return;
    event.preventDefault();
    $("searchInput").value = item.textContent.trim();
    $("suggestions").hidden = true;
    runSearch();
  });

  document.addEventListener("click", (event) => {
    if (!event.target.closest(".search")) $("suggestions").hidden = true;
  });

  $("genreFilter")?.addEventListener("change", () => runSearch());
  $("ratingFilter")?.addEventListener("input", () => {
    const value = Number($("ratingFilter").value);
    $("ratingValue").textContent = value === 0 ? "Any" : `${value.toFixed(1)}+`;
  });
  $("ratingFilter")?.addEventListener("change", () => runSearch());

  $("clearFilters")?.addEventListener("click", (event) => {
    event.preventDefault();
    $("genreFilter").value = "";
    $("ratingFilter").value = "0";
    $("ratingValue").textContent = "Any";
    runSearch();
  });

  $("loadMoreButton")?.addEventListener("click", () => runSearch({ append: true }));
  $("refreshHistory")?.addEventListener("click", loadHistory);
  $("clearHistory")?.addEventListener("click", clearHistory);
  $("historyList")?.addEventListener("click", (event) => {
    const button = event.target.closest(".history-query");
    if (!button) return;
    $("searchInput").value = button.dataset.query || button.textContent.trim();
    window.scrollTo({ top: 0, behavior: "smooth" });
    runSearch();
  });
}

async function checkBackend() {
  // Keep the startup check lightweight. /api/search/meta can be slow while
  // the search index is warming up, and it must not compete with or overwrite
  // a real search already started by the user.
  const requestIdAtStart = searchRequestId;

  try {
    await fetchJson("/api/health", {}, 7000);

    // Only update the global status if no search began while this check ran.
    if (searchRequestId === requestIdAtStart && !activeSearchController) {
      setStatus("Connected to CineSearch backend.", "success");
    }
  } catch (error) {
    console.error("Backend health check failed:", error);

    // A late startup check must never replace the result/error of a search.
    if (searchRequestId === requestIdAtStart && !activeSearchController) {
      setStatus(`Backend connection issue: ${error.message}. Check that Flask is running.`, "error");
    }
  }
}

function initializeRecommendations() {
  setupCardClicks();
  if (!("IntersectionObserver" in window)) {
    loadPopularRecommendations();
    loadGenreRecommendations("Comedy");
    loadPersonalizedRecommendations();
    return;
  }

  let popularStarted = false;
  let genreStarted = false;
  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      if (entry.target.id === "popularRecommendations" && !popularStarted) {
        popularStarted = true;
        loadPopularRecommendations();
      } else if (entry.target.id === "genreRecommendations" && !genreStarted) {
        genreStarted = true;
        loadGenreRecommendations("Comedy");
      } else if (["genreAffinityRecommendations", "cooccurrenceRecommendations", "jaccardRecommendations"].includes(entry.target.id)) {
        loadPersonalizedRecommendations();
      }
      observer.unobserve(entry.target);
    }
  }, { rootMargin: "250px 0px" });

  ["popularRecommendations", "genreRecommendations", "genreAffinityRecommendations", "cooccurrenceRecommendations", "jaccardRecommendations"].forEach((id) => {
    const element = $(id);
    if (element) observer.observe(element);
  });
}

// Start only after the HTML elements exist (script is at the end of body).
setupCardClicks();
setupModalControls();
setupSearchControls();
checkBackend();
loadGenres();
loadHistory();
initializeRecommendations();
