import json
import io
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pycountry

# Step 2 of Resume Matcher re-scores this many postings at a time against their own full descriptions.
WINDOW_SIZE = 200

WEBSITE_DIR = Path(__file__).resolve().parent
MATRIX_DIR = WEBSITE_DIR.parent / "Job_Matrix"
_matrix = {"store": None, "mtime": None}
RESUME_PROFILES_PATH = WEBSITE_DIR.parent / "Resume_Matcher" / "data" / "profiles.json"
_resume_lock = threading.Lock()
TITLE_INDEX_SCRIPT = WEBSITE_DIR.parent / "Resume_Matcher" / "title_index.py"
TITLE_INDEX_PATH = WEBSITE_DIR.parent / "Resume_Matcher" / "data" / "title_embeddings.sqlite3"
TITLE_INDEX_LOG = WEBSITE_DIR.parent / "Resume_Matcher" / "data" / "title_index.log"
CLUSTER_SCRIPT = WEBSITE_DIR.parent / "Resume_Matcher" / "cluster_matching.py"
sys.path.insert(0, str(WEBSITE_DIR.parent / "Resume_Matcher"))
import degree_parser
import career_op_export

_title_lock = threading.Lock()
_title_index_cache = {"stamp": None, "data": None}
_title_query_cache = {}
_title_builder = None
_cluster_lock = threading.Lock()
_cluster_positions_cache = {"key": None, "data": None}
_experience_embedding_cache = {}


class ResumeConflict(Exception):
    """A candidate profile was changed since it was loaded."""


def load_resume_profiles():
    try:
        with RESUME_PROFILES_PATH.open(encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as error:
        raise OSError("The candidate profiles file contains invalid JSON.") from error
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
        raise OSError("The candidate profiles file has an invalid format.")
    if any(
        not isinstance(item, dict)
        or not isinstance(item.get("id"), str)
        or type(item.get("version")) is not int
        or not isinstance(item.get("name"), str)
        or not isinstance(item.get("experiences"), list)
        for item in data["profiles"]
    ):
        raise OSError("The candidate profiles file has an invalid format.")
    if len({item["id"] for item in data["profiles"]}) != len(data["profiles"]):
        raise OSError("The candidate profiles file has duplicate IDs.")
    try:
        for item in data["profiles"]:
            cleaned = validate_resume_profile(item)
            item["education"] = cleaned["education"]
            item["activities"] = cleaned["activities"]
    except ValueError as error:
        raise OSError(f"The candidate profiles file has invalid data: {error}") from error
    return data["profiles"]


def save_resume_profiles(profiles):
    folder = RESUME_PROFILES_PATH.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=folder, prefix=".profiles-", suffix=".tmp",
            delete=False,
        ) as file:
            temp_path = Path(file.name)
            json.dump({"profiles": profiles}, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temp_path, RESUME_PROFILES_PATH)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def validate_resume_profile(data):
    if not isinstance(data, dict):
        raise ValueError("A candidate profile is required.")
    name = data.get("name")
    experiences = data.get("experiences")
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        raise ValueError("Candidate name is required and must be at most 200 characters.")
    if not isinstance(experiences, list) or len(experiences) > 200:
        raise ValueError("Work experience must be a list of at most 200 entries.")
    cleaned = []
    for experience in experiences:
        if not isinstance(experience, dict):
            raise ValueError("Invalid work experience entry.")
        values = {}
        for field, limit in (("title", 200), ("company", 200), ("start", 7), ("end", 7), ("description", 10000)):
            value = experience.get(field, "")
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError(f"Invalid {field} in work experience.")
            values[field] = value.strip()
        current = experience.get("current", False)
        if not isinstance(current, bool):
            raise ValueError("Current job must be true or false.")
        if not values["title"]:
            raise ValueError("Each work experience entry requires a job title.")
        for field in ("start", "end"):
            if values[field] and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", values[field]):
                raise ValueError("Dates must use the YYYY-MM format.")
        if current and values["end"]:
            raise ValueError("A current job cannot have an end date.")
        if values["start"] and values["end"] and values["end"] < values["start"]:
            raise ValueError("End date must not be before start date.")
        values["current"] = current
        cleaned.append(values)
    return {
        "name": name.strip(),
        "experiences": cleaned,
        "activities": validate_activities(data.get("activities")),
        "education": validate_education(data.get("education")),
    }


def validate_activities(data):
    if data is None:
        data = []
    if not isinstance(data, list) or len(data) > 200:
        raise ValueError("Projects and activities must be a list of at most 200 entries.")
    cleaned = []
    for activity in data:
        if not isinstance(activity, dict):
            raise ValueError("Invalid project or activity entry.")
        values = {}
        for field, limit in (("name", 200), ("role", 200), ("description", 10000)):
            value = activity.get(field, "")
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError(f"Invalid {field} in project or activity.")
            values[field] = value.strip()
        if not values["name"]:
            raise ValueError("Each project or activity requires a name.")
        if not values["description"]:
            raise ValueError(f"Add a description for '{values['name']}' to place it on the Job Matrix.")
        cleaned.append(values)
    return cleaned


def validate_education(data):
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Invalid education.")
    highest = data.get("highest_degree", "")
    if highest != "" and highest not in degree_parser.DEGREE_LEVELS:
        raise ValueError("Unknown highest degree.")
    for field in ("has_masters", "has_associate"):
        if not isinstance(data.get(field, False), bool):
            raise ValueError("Degree answers must be true or false.")
    title = data.get("degree_title", "")
    if not isinstance(title, str) or len(title) > 200:
        raise ValueError("Degree title must be at most 200 characters.")
    education = {
        "highest_degree": highest,
        "has_masters": data.get("has_masters", False) and highest == "doctorate",
        "has_associate": data.get("has_associate", False) and highest in ("bachelors", "masters", "doctorate"),
        "degree_title": title.strip(),
    }
    for field in ("licenses", "certifications"):
        items = data.get(field, [])
        if not isinstance(items, list) or len(items) > 50 or any(
            not isinstance(item, str) or len(item) > 200 for item in items
        ):
            raise ValueError(f"{field.capitalize()} must be a list of at most 50 entries of 200 characters.")
        education[field] = [item.strip() for item in items if item.strip()]
    return education


def change_resume_profile(data):
    if not isinstance(data, dict):
        raise ValueError("Invalid request.")
    action = data.get("action")
    if action not in ("create", "update", "delete"):
        raise ValueError("Unknown profile action.")
    with _resume_lock:
        profiles = load_resume_profiles()
        if action == "create":
            profile = validate_resume_profile(data.get("profile"))
            profile.update(id=uuid.uuid4().hex, version=1)
            profiles.append(profile)
        else:
            profile = next((item for item in profiles if item.get("id") == data.get("id")), None)
            if profile is None:
                raise ValueError("Candidate profile not found.")
            if type(data.get("version")) is not int or data["version"] != profile["version"]:
                raise ResumeConflict("This profile changed in another tab. Reload before saving.")
            if action == "delete":
                profiles.remove(profile)
            else:
                updated = validate_resume_profile(data.get("profile"))
                profile.update(updated)
                profile["version"] += 1
        save_resume_profiles(profiles)
        return {"profiles": profiles, "id": profile["id"]}


class TitleIndexUnavailable(Exception):
    """The title index is missing or incomplete."""


def title_index_module():
    folder = str(TITLE_INDEX_SCRIPT.parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import title_index
    return title_index


def title_model_python():
    configured = os.environ.get("RESUME_MATCHER_PYTHON")
    if configured:
        return configured
    venv = WEBSITE_DIR.parent.parent / "embedding models" / ".venv"
    return next(
        (str(path) for path in (venv / "bin" / "python", venv / "Scripts" / "python.exe") if path.is_file()),
        sys.executable,
    )


def start_title_index():
    global _title_builder
    with _title_lock:
        if _title_builder is not None and _title_builder.poll() is None:
            return {"status": "building", "message": "Title index build is already running."}
        TITLE_INDEX_LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TITLE_INDEX_LOG.open("w", encoding="utf-8") as log:
            _title_builder = subprocess.Popen(
                [title_model_python(), "-u", str(TITLE_INDEX_SCRIPT), "build"],
                stdout=log, stderr=subprocess.STDOUT,
            )
        return {"status": "building", "message": "Title index build started."}


def title_index_status():
    with _title_lock:
        if _title_builder is not None:
            code = _title_builder.poll()
            status = "building" if code is None else "ready" if code == 0 else "failed"
            message = ""
            if TITLE_INDEX_LOG.exists():
                with TITLE_INDEX_LOG.open("rb") as file:
                    file.seek(0, os.SEEK_END)
                    file.seek(max(0, file.tell() - 4096))
                    lines = file.read().decode("utf-8", errors="replace").splitlines()
                    message = lines[-1] if lines else ""
            return {"status": status, "message": message}
        if TITLE_INDEX_PATH.is_file():
            return {"status": "available", "message": "Update the index when new job titles are added."}
        return {"status": "missing", "message": "Build the title index before searching."}


def load_title_index():
    import numpy as np

    if not TITLE_INDEX_PATH.is_file():
        raise TitleIndexUnavailable("Title index not found. Build the title index first.")
    stamp = (TITLE_INDEX_PATH.stat().st_mtime_ns, TITLE_INDEX_PATH.stat().st_size)
    with _title_lock:
        if _title_index_cache["stamp"] == stamp:
            return _title_index_cache["data"]
        model = title_index_module()
        with sqlite3.connect(f"file:{TITLE_INDEX_PATH}?mode=ro", uri=True) as conn:
            conn.execute("BEGIN")
            metadata = dict(conn.execute("SELECT key, value FROM metadata"))
            if metadata != {"model": model.MODEL_KEY, "dimensions": str(model.DIMENSIONS)}:
                raise OSError("Title index model or format is incompatible.")
            count = conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
            vectors = np.empty((count, model.DIMENSIONS), dtype=np.float32)
            lookup = {}
            for index, (title, raw) in enumerate(conn.execute("SELECT title, embedding FROM titles ORDER BY rowid")):
                if not isinstance(title, str) or not isinstance(raw, bytes) or len(raw) != model.DIMENSIONS * 2:
                    raise OSError("Title index contains invalid embeddings.")
                lookup[title] = index
                vectors[index] = np.frombuffer(raw, dtype="<f2")
        norms = np.linalg.norm(vectors, axis=1)
        if not np.isfinite(norms).all() or np.any(norms == 0):
            raise OSError("Title index contains invalid embeddings.")
        vectors /= norms[:, None]
        data = (lookup, vectors)
        _title_index_cache.update(stamp=stamp, data=data)
        _title_query_cache.clear()
        return data


def score_title_index(titles, vectors):
    import numpy as np

    key = (id(vectors), *titles)
    with _title_lock:
        if key in _title_query_cache:
            return _title_query_cache[key][1:]
        env = os.environ.copy()
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        try:
            result = subprocess.run(
                [title_model_python(), str(TITLE_INDEX_SCRIPT), "encode"],
                input=json.dumps(titles), capture_output=True, text=True, env=env, timeout=180, check=True,
            )
        except subprocess.CalledProcessError as error:
            raise OSError(f"Could not load the local title model: {error.stderr[-1200:]}") from error
        except subprocess.TimeoutExpired as error:
            raise OSError("The title model timed out.") from error
        try:
            queries = np.asarray(json.loads(result.stdout), dtype=np.float32)
        except (ValueError, TypeError) as error:
            raise OSError("The title model returned invalid output.") from error
        if queries.shape != (len(titles), vectors.shape[1]) or not np.isfinite(queries).all():
            raise OSError("The title model returned invalid vectors.")
        norms = np.linalg.norm(queries, axis=1)
        if np.any(norms == 0):
            raise OSError("The title model returned a zero vector.")
        queries /= norms[:, None]
        scores = np.full(len(vectors), -np.inf, dtype=np.float32)
        best = np.zeros(len(vectors), dtype=np.int32)
        exact = []
        for i, query in enumerate(queries):
            candidate = np.einsum("ij,j->i", vectors, query)
            exact.append(np.flatnonzero(candidate >= 1 - 1e-6))
            better = candidate > scores
            scores[better] = candidate[better]
            best[better] = i
        if len(_title_query_cache) >= 8:
            _title_query_cache.pop(next(iter(_title_query_cache)))
        _title_query_cache[key] = (vectors, scores, best, exact)
        return scores, best, exact


def run_cluster_worker(command, *, folder=None, descriptions=None):
    env = os.environ.copy()
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", OPENBLAS_NUM_THREADS="2", OMP_NUM_THREADS="2")
    python = os.environ.get("JOB_MATRIX_PYTHON") or title_model_python()
    args = [python, str(CLUSTER_SCRIPT), command]
    if folder is not None:
        args += ["--matrix", str(folder), "--index", str(TITLE_INDEX_PATH)]
    try:
        result = subprocess.run(
            args, input=json.dumps(descriptions).encode() if descriptions is not None else None,
            capture_output=True, env=env, timeout=600, check=True,
        )
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode("utf-8", errors="replace")[-1500:]
        raise OSError(f"Could not calculate matrix positions: {detail}") from error
    except subprocess.TimeoutExpired as error:
        raise OSError("Calculating matrix positions timed out.") from error
    return io.BytesIO(result.stdout)


def cluster_title_positions(store, vectors):
    import numpy as np

    folder = Path(_matrix["mtime"][0])
    if json.loads((folder / "meta.json").read_text(encoding="utf-8"))["version"] != store.version:
        raise TitleIndexUnavailable("The Job Matrix changed; retry the search.")
    stamp = (TITLE_INDEX_PATH.stat().st_mtime_ns, TITLE_INDEX_PATH.stat().st_size)
    key = (store.version, str(folder), stamp, id(vectors))
    with _cluster_lock:
        if _cluster_positions_cache["key"] == key:
            return _cluster_positions_cache["data"]
        if _title_index_cache["stamp"] != stamp or _title_index_cache["data"][1] is not vectors:
            raise TitleIndexUnavailable("The title index changed; retry the search.")
        data = run_cluster_worker("title-positions", folder=folder)
        try:
            positions = np.load(data, allow_pickle=False)
            estimated = np.load(data, allow_pickle=False)
            link_nodes = np.load(data, allow_pickle=False)
            link_weights = np.load(data, allow_pickle=False)
        except (ValueError, EOFError) as error:
            raise OSError("The matrix placement worker returned invalid data.") from error
        if (
            positions.shape != (len(vectors), 3) or estimated.shape != (len(vectors),)
            or estimated.dtype != np.bool_ or not np.isfinite(positions).all()
            or link_nodes.ndim != 2 or link_nodes.shape[0] != len(vectors)
            or link_weights.shape != link_nodes.shape or not np.isfinite(link_weights).all()
            or link_nodes.min() < 0 or link_nodes.max() >= len(store._embeddings)
        ):
            raise OSError("The matrix placement worker returned invalid positions.")
        if stamp != (TITLE_INDEX_PATH.stat().st_mtime_ns, TITLE_INDEX_PATH.stat().st_size):
            raise TitleIndexUnavailable("The title index changed while placing jobs; retry the search.")
        _cluster_positions_cache.update(key=key, data=(positions, estimated, link_nodes, link_weights))
        return positions, estimated, link_nodes, link_weights


def cluster_experience_embeddings(descriptions):
    import numpy as np

    key = tuple(descriptions)
    with _cluster_lock:
        if key in _experience_embedding_cache:
            return _experience_embedding_cache[key]
        data = run_cluster_worker("experience-embeddings", descriptions=descriptions)
        try:
            vectors = np.load(data, allow_pickle=False)
        except (ValueError, EOFError) as error:
            raise OSError("The matrix model returned invalid embeddings.") from error
        if vectors.ndim != 2 or len(vectors) != len(descriptions) or not np.isfinite(vectors).all():
            raise OSError("The matrix model returned invalid embeddings.")
        if len(_experience_embedding_cache) >= 8:
            _experience_embedding_cache.pop(next(iter(_experience_embedding_cache)))
        _experience_embedding_cache[key] = vectors
        return vectors


def cluster_scores(conn, profile, titles, exact, lookup, title_positions, store):
    return anchor_scores(cluster_anchors(conn, profile, titles, exact, lookup, title_positions, store), title_positions, store)


def cluster_anchors(conn, profile, titles, exact, lookup, title_positions, store):
    """3D matrix position of each work experience."""
    import numpy as np

    names = [None] * len(lookup)
    for title, index in lookup.items():
        names[index] = title
    exact_by_title = dict(zip(titles, exact))
    possible = {names[int(index)] for indexes in exact for index in indexes}
    counts = {}
    possible = list(possible)
    for start in range(0, len(possible), 500):
        batch = possible[start:start + 500]
        rows = conn.execute(
            f"SELECT job_title, COUNT(*) FROM job_postings WHERE job_title IN ({','.join('?' for _ in batch)}) GROUP BY job_title",
            batch,
        )
        counts.update(rows)
    anchors = [None] * len(profile["experiences"])
    descriptions = []
    missing = []
    for i, experience in enumerate(profile["experiences"]):
        title = experience["title"]
        indexes = [int(index) for index in exact_by_title[title] if names[int(index)] in counts]
        if indexes:
            positions = np.repeat(title_positions[indexes], [counts[names[index]] for index in indexes], axis=0)
            anchors[i] = np.median(positions, axis=0)
        else:
            description = experience.get("description", "").strip()
            if not description:
                raise ValueError(f"Add a work description for '{title}' to place it on the Job Matrix.")
            missing.append(i)
            descriptions.append(description)
    if missing:
        folder = str(CLUSTER_SCRIPT.parent)
        if folder not in sys.path:
            sys.path.insert(0, folder)
        from cluster_matching import interpolate_positions
        vectors = cluster_experience_embeddings(descriptions)
        placed = interpolate_positions(vectors, store._embeddings, store.pos)
        for i, position in zip(missing, placed):
            anchors[i] = position
    return np.asarray(anchors, dtype=np.float32)


def activity_vectors(activities):
    import numpy as np

    vectors = cluster_experience_embeddings([activity["description"] for activity in activities])
    return (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).astype(np.float32)


def activity_scores(activities, link_nodes, link_weights, store):
    """Score every job title against each activity in the full embedding space.

    An activity's description is compared with every matrix node, and each title takes the
    weighted similarity of the nodes it is linked to. Similarities are rescaled on a fixed
    floor-to-ceiling range, so a vague activity cannot score as high as a strongly matching
    one. Activities are then combined with a soft maximum: the best match dominates, other
    relevant ones add a small bonus, and weak ones never lower the score.
    """
    import numpy as np

    vectors = activity_vectors(activities)
    nodes = np.asarray(store._embeddings, dtype=np.float32)
    nodes /= np.linalg.norm(nodes, axis=1, keepdims=True)
    node_similarity = vectors @ nodes.T
    del nodes
    ranks = np.empty((len(activities), len(link_nodes)), dtype=np.float32)
    for i, similarity in enumerate(node_similarity):
        per_title = (similarity[link_nodes] * link_weights).sum(axis=1)
        ranks[i] = np.clip(
            (per_title - ACTIVITY_SIMILARITY_FLOOR) / (ACTIVITY_SIMILARITY_CEILING - ACTIVITY_SIMILARITY_FLOOR), 0, 1,
        )
    return soft_max_blend(ranks)


def distance_scale(store):
    import numpy as np

    center = np.median(store.pos, axis=0)
    scale = float(np.median(np.linalg.norm(store.pos - center, axis=1)))
    if not np.isfinite(scale) or scale <= 0:
        raise OSError("The Job Matrix does not have enough distinct positions for distance scoring.")
    return scale


def anchor_scores(anchors, title_positions, store):
    import numpy as np

    scale = distance_scale(store)
    distances = np.stack([np.linalg.norm(title_positions - anchor, axis=1) for anchor in anchors])
    score, best = soft_max_blend(1.0 / (1.0 + distances / scale))
    return score, best, np.take_along_axis(distances, best[None, :], axis=0)[0].astype(np.float32)


def soft_max_blend(similarities):
    """Combine per-entry similarities (entries x titles) into one score per title.

    The best entry dominates, other relevant entries add a small bonus, and weak ones never lower
    the score, so a candidate with several unrelated directions is judged by the closest one.
    """
    import numpy as np

    top = similarities.max(axis=0)
    bonus = SOFTMAX_TEMPERATURE * np.log(np.exp((similarities - top) / SOFTMAX_TEMPERATURE).sum(axis=0))
    return np.minimum(top + bonus, 1.0).astype(np.float32), similarities.argmax(axis=0).astype(np.int32)


class MatrixStale(Exception):
    """The matrix was updated since this page loaded it."""


def matrix_store():
    """Job Matrix data, loaded on first use and reloaded when job_matrix.py publishes a new version."""
    import sys
    if str(MATRIX_DIR) not in sys.path:
        sys.path.insert(0, str(MATRIX_DIR))
    from matrix_store import current_data_dir
    folder = current_data_dir()
    meta = folder / "meta.json"
    if not meta.exists():
        raise FileNotFoundError('Job Matrix data not built. Run: python Job_Matrix/job_matrix.py update')
    stamp = (str(folder), meta.stat().st_mtime)
    if _matrix["store"] is None or _matrix["mtime"] != stamp:
        from matrix_store import MatrixStore
        _matrix["store"], _matrix["mtime"] = MatrixStore(folder), stamp
    return _matrix["store"]


def matrix_api(path, params):
    store = matrix_store()
    # Pages send the version they loaded; ids from an older version would point at the wrong jobs.
    version = params.get("v", [""])[0]
    if version and version != store.version and path != "/api/matrix/graph":
        raise MatrixStale("The Job Matrix was updated")
    # countries=US,CA,?? limits everything to jobs seen in those countries; omitted means all.
    requested = {code.strip().upper() for code in params.get("countries", [""])[0].split(",") if code.strip()}
    chosen = store.selection(requested)
    if path == "/api/matrix/graph":
        return store.graph_payload()
    if path == "/api/matrix/countries":
        return store.country_list()
    if path == "/api/matrix/filter":
        active = store.active_mask(chosen)
        return {"all": chosen is None, "count": int(active.sum()),
                "active": None if chosen is None else [i for i, on in enumerate(active) if on]}
    if path == "/api/matrix/search":
        query = params.get("q", [""])[0].strip()
        return {"results": store.search(query, 12, chosen) if query else []}
    try:
        if path == "/api/matrix/node":
            node = int(params.get("id", [""])[0])
        else:
            src, dst = int(params.get("from", [""])[0]), int(params.get("to", [""])[0])
    except ValueError:
        raise ValueError("numeric node ids required")
    if path == "/api/matrix/node":
        if not 0 <= node < store.n:
            raise ValueError("unknown node")
        return store.detail(node, chosen=chosen)
    if not (0 <= src < store.n and 0 <= dst < store.n):
        raise ValueError("unknown node")
    return store.paths(src, dst, chosen)

DATABASE_PATH = WEBSITE_DIR.parent / "The_Database" / "job_data.db"
PAGE_SIZE = 25
EXPORT_LIMIT = 1000  # most jobs one export may add to the career_op database# Work and activity weights apply when both sections exist; an empty section's weight moves to the other.
WORK_WEIGHT, ACTIVITY_WEIGHT, TITLE_WEIGHT, QUALIFICATION_WEIGHT = 0.35, 0.35, 0.10, 0.20
# Lower is closer to taking only the best work entry or activity; higher is closer to averaging them.
SOFTMAX_TEMPERATURE = 0.08
# Raw cosine between an activity description and a job title's matrix embedding: unrelated titles sit
# near the floor and a strong match near the ceiling. Remeasure if the Job Matrix model changes.
ACTIVITY_SIMILARITY_FLOOR, ACTIVITY_SIMILARITY_CEILING = 0.20, 0.60
# Same idea for a posting's own full description: unrelated postings measure about 0.20 and strong matches 0.40-0.50.
POSTING_ACTIVITY_FLOOR, POSTING_ACTIVITY_CEILING = 0.20, 0.50
PREFETCH_MARGIN = 4 * PAGE_SIZE  # start scoring the next window when the page is this close to the end of one
MATCH_WAIT_SECONDS = 15  # how long a request waits before answering "still working"
MATCH_SESSION_LIMIT = 3
MATCH_SESSION_TTL = 1800
POSTING_VECTOR_CACHE_LIMIT = 30000
ACTIVE_DAYS = 3
# Posting-age filter: value -> SQL condition on the effective posting date.
RECENT_DAYS = {"7d": 7, "14d": 14, "30d": 30}

# Published date and last scanned are ISO-8601 strings in mixed formats,
# so julianday() normalizes them. Missing published dates become NULL.
PUBLISHED = "julianday(NULLIF(j.published_date, ''))"
SCANNED = "julianday(NULLIF(j.last_scanned, ''))"

SORT_ORDERS = {
    # Published jobs first, newest first; unpublished jobs go to the end.
    "published": f"{PUBLISHED} IS NULL, {PUBLISHED} DESC, {SCANNED} DESC",
    "scanned": f"{SCANNED} IS NULL, {SCANNED} DESC",
    # Published day descending, then last scanned descending within the same day;
    # unpublished jobs follow, ordered by last scanned.
    "mixed": f"{PUBLISHED} IS NULL, date(j.published_date) DESC, {SCANNED} DESC",
}


_ats_cache = {"at": 0, "data": None}
ATS_CACHE_SECONDS = 300


def ats_stats():
    """Active postings per ATS vendor, using each company's latest source row."""
    if _ats_cache["data"] and time.time() - _ats_cache["at"] < ATS_CACHE_SECONDS:
        return _ats_cache["data"]
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        rows = conn.execute(
            f"""SELECT COALESCE(s.ats_vendor, 'Unknown'), SUM(j.n)
                FROM (SELECT company_id, COUNT(*) AS n FROM job_postings j
                      WHERE {SCANNED} >= julianday('now', '-{ACTIVE_DAYS} days')
                      GROUP BY company_id) j
                JOIN sources s ON s.source_id =
                     (SELECT MAX(source_id) FROM sources WHERE company_id = j.company_id)
                GROUP BY 1 ORDER BY 2 DESC"""
        ).fetchall()
    total = sum(n for _, n in rows)
    data = {"total": total, "vendors": [{"name": v, "count": n} for v, n in rows]}
    _ats_cache.update(at=time.time(), data=data)
    return data


_timeline_cache = {"at": 0, "data": None}


def posting_timeline():
    """Postings per day per ATS vendor, from the oldest source scan date to today."""
    if _timeline_cache["data"] and time.time() - _timeline_cache["at"] < ATS_CACHE_SECONDS:
        return _timeline_cache["data"]
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(job_postings)")}
        posted = "NULLIF(published_date, '')"
        if "created_at" in columns:
            posted = f"COALESCE({posted}, created_at)"
        start = conn.execute("SELECT date(MIN(created_at)) FROM sources").fetchone()[0]
        end = conn.execute("SELECT date('now', 'localtime')").fetchone()[0]
        rows = conn.execute(
            f"""SELECT COALESCE(s.ats_vendor, 'Unknown'), d.day, SUM(d.n)
                FROM (SELECT company_id, date({posted}) AS day, COUNT(*) AS n
                      FROM job_postings WHERE {posted} IS NOT NULL
                      GROUP BY company_id, day) d
                JOIN sources s ON s.source_id =
                     (SELECT MAX(source_id) FROM sources WHERE company_id = d.company_id)
                WHERE d.day BETWEEN ? AND ?
                GROUP BY 1, 2""",
            (start, end),
        ).fetchall()
        days = [r[0] for r in conn.execute(
            """WITH RECURSIVE days(day) AS (
                   SELECT ? UNION ALL SELECT date(day, '+1 day') FROM days WHERE day < ?)
               SELECT day FROM days""", (start, end))] if start else []
    index = {day: i for i, day in enumerate(days)}
    series = {}
    for vendor, day, n in rows:
        series.setdefault(vendor, [0] * len(days))[index[day]] = n
    # Days where every vendor is 0 were never logged, so they are left out.
    keep = [i for i in range(len(days)) if any(c[i] for c in series.values())]
    data = {
        "dates": [days[i] for i in keep],
        "series": [{"name": v, "counts": [c[i] for i in keep]} for v, c in series.items()],
    }
    _timeline_cache.update(at=time.time(), data=data)
    return data


def escape_like(term):
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def top_cities():
    """Top 25 cities by job posting count (both US and foreign)."""
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        rows = conn.execute("""
            SELECT city_name, state_abbv, country, COUNT(*) as count
            FROM locations
            WHERE city_name IS NOT NULL AND city_name != ''
            AND country IS NOT NULL AND country != ''
            GROUP BY city_name, state_abbv, country
            ORDER BY count DESC
            LIMIT 25
        """).fetchall()
    return {"cities": [{"city": r[0], "state": r[1], "country": r[2], "count": r[3]} for r in rows]}


def top_us_states():
    """Top 10 US states by job posting count."""
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        rows = conn.execute("""
            SELECT state_abbv, country, COUNT(*) as count
            FROM locations
            WHERE state_abbv IS NOT NULL AND state_abbv != ''
            AND country = 'US'
            GROUP BY state_abbv, country
            ORDER BY count DESC
            LIMIT 10
        """).fetchall()
    return {"states": [{"state": r[0], "country": r[1], "count": r[2]} for r in rows]}


def top_countries():
    """Top 3 countries by job posting count."""
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        rows = conn.execute("""
            SELECT country, COUNT(*) as count
            FROM locations
            WHERE country IS NOT NULL AND country != ''
            GROUP BY country
            ORDER BY count DESC
            LIMIT 3
        """).fetchall()
    countries = []
    for code, count in rows:
        try:
            country_obj = pycountry.countries.get(alpha_2=code)
            name = country_obj.name if country_obj else code
        except (AttributeError, KeyError):
            name = code
        countries.append({"code": code, "name": name, "count": count})
    return {"countries": countries}


def add_bookmark(session_id, job_id):
    """Add a bookmark for a job posting. Returns success status."""
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        # Verify job exists
        if not conn.execute("SELECT 1 FROM job_postings WHERE job_posting_id = ?", (job_id,)).fetchone():
            raise ValueError("Job posting not found")
    
    with sqlite3.connect(DATABASE_PATH) as conn:
        try:
            conn.execute(
                "INSERT INTO bookmarks (job_posting_id, session_id) VALUES (?, ?)",
                (job_id, session_id)
            )
            conn.commit()
            return {"success": True, "message": "Bookmark added"}
        except sqlite3.IntegrityError:
            return {"success": False, "message": "Already bookmarked"}


def remove_bookmark(session_id, job_id):
    """Remove a bookmark. Returns success status."""
    with sqlite3.connect(DATABASE_PATH) as conn:
        cursor = conn.execute(
            "DELETE FROM bookmarks WHERE job_posting_id = ? AND session_id = ?",
            (job_id, session_id)
        )
        conn.commit()
        return {"success": cursor.rowcount > 0, "message": "Bookmark removed" if cursor.rowcount > 0 else "Bookmark not found"}


def get_bookmarks(session_id, page=1):
    """Get bookmarks for a session with full job details."""
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        
        # Get total count
        total = conn.execute(
            "SELECT COUNT(*) FROM bookmarks WHERE session_id = ?", (session_id,)
        ).fetchone()[0]
        
        # Get bookmarked jobs with details
        rows = conn.execute(f"""
            SELECT j.job_posting_id AS id, s.ats_vendor, j.job_title AS title, c.slug_name AS company,
                   j.published_date, j.last_scanned, j.employment_type, j.job_remote,
                   j.compensation_summary, j.job_url, j.job_description AS description,
                   b.created_at AS bookmarked_at
            FROM bookmarks b
            JOIN job_postings j ON j.job_posting_id = b.job_posting_id
            LEFT JOIN companies c ON c.company_id = j.company_id
            LEFT JOIN sources s ON s.source_id =
                 (SELECT MAX(source_id) FROM sources WHERE company_id = j.company_id)
            WHERE b.session_id = ?
            ORDER BY b.created_at DESC
            LIMIT ? OFFSET ?
        """, (session_id, PAGE_SIZE, (page - 1) * PAGE_SIZE)).fetchall()
        
        jobs = [dict(row) for row in rows]
        
        # Get locations for these jobs
        has_locations = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='locations'"
        ).fetchone()
        if has_locations and jobs:
            ids = [job["id"] for job in jobs]
            location_columns = {row["name"] for row in conn.execute("PRAGMA table_info(locations)")}
            remote = "is_remote" if "is_remote" in location_columns else "0 AS is_remote"
            hybrid = "is_hybrid" if "is_hybrid" in location_columns else "0 AS is_hybrid"
            location_rows = conn.execute(
                f"""SELECT DISTINCT job_posting_id, city_name, state_abbv, country, {remote}, {hybrid}
                    FROM locations WHERE job_posting_id IN ({','.join('?' for _ in ids)})
                    ORDER BY country, state_abbv, city_name""", ids
            ).fetchall()
            by_job = {}
            for row in location_rows:
                by_job.setdefault(row["job_posting_id"], []).append({
                    name: row[name] for name in ("city_name", "state_abbv", "country", "is_remote", "is_hybrid")
                })
            for job in jobs:
                job["locations"] = by_job.get(job["id"], [])
        else:
            for job in jobs:
                job["locations"] = []
    
    return {
        "total": total,
        "page": page,
        "pages": max(1, -(-total // PAGE_SIZE)),
        "jobs": jobs,
    }


def is_bookmarked(session_id, job_id):
    """Check if a job is bookmarked by the session."""
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        result = conn.execute(
            "SELECT 1 FROM bookmarks WHERE job_posting_id = ? AND session_id = ?",
            (job_id, session_id)
        ).fetchone()
        return {"bookmarked": bool(result)}


def location_options():
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='locations'").fetchone():
            return {"available": False, "countries": []}
        columns = {row[1] for row in conn.execute("PRAGMA table_info(locations)")}
        if not {"country", "state_abbv", "city_name"} <= columns:
            raise sqlite3.DatabaseError("The locations table is missing required columns")
        rows = conn.execute("""
            SELECT DISTINCT country, state_abbv, city_name FROM locations
            WHERE country IS NOT NULL AND country != ''
            ORDER BY country, state_abbv, city_name
        """).fetchall()
    countries = {}
    state_names = {subdivision.code: subdivision.name for subdivision in pycountry.subdivisions
                   if subdivision.country_code in ("US", "CA")}
    for country, state, city in rows:
        item = countries.setdefault(country, {"code": country, "states": {}, "state_names": {}, "cities": []})
        if state:
            cities = item["states"].setdefault(state, [])
            item["state_names"][state] = state_names.get(f"{country}-{state}", state)
            if city:
                cities.append(city)
        elif city:
            item["cities"].append(city)
    return {"available": True, "countries": list(countries.values())}


def location_condition(value):
    try:
        selections = json.loads(value)
    except (ValueError, TypeError) as error:
        raise ValueError("Invalid location filter JSON") from error
    if not isinstance(selections, list) or not selections:
        raise ValueError("Location filter must be a non-empty list")
    clauses, args = [], []
    for selection in selections:
        if not isinstance(selection, dict):
            raise ValueError("Invalid country selection")
        country = selection.get("country")
        states = selection.get("states", {})
        cities = selection.get("cities", [])
        if (not isinstance(country, str) or not country.strip()
                or not isinstance(states, dict) or not isinstance(cities, list)
                or (states and cities)):
            raise ValueError("Invalid country, state, or city selection")
        if any(not isinstance(city, str) or not city.strip() for city in cities):
            raise ValueError("Invalid city selection")
        parts = ["l.country = ?"]
        args.append(country)
        state_clauses = []
        for state, state_cities in states.items():
            if (not isinstance(state, str) or not state.strip()
                    or not isinstance(state_cities, list)
                    or any(not isinstance(city, str) or not city.strip() for city in state_cities)):
                raise ValueError("Invalid state or city selection")
            state_clause = "l.state_abbv = ?"
            args.append(state)
            if state_cities:
                state_clause += f" AND l.city_name IN ({','.join('?' for _ in state_cities)})"
                args.extend(state_cities)
            state_clauses.append(f"({state_clause})")
        if state_clauses:
            parts.append(f"({' OR '.join(state_clauses)})")
        elif cities:
            parts.append(f"l.city_name IN ({','.join('?' for _ in cities)})")
            args.extend(cities)
        clauses.append(f"({' AND '.join(parts)})")
    return "j.job_posting_id IN (SELECT l.job_posting_id FROM locations l WHERE " + " OR ".join(clauses) + ")", args


def search_jobs(params):
    title = params.get("title", [""])[0].strip()
    description = params.get("description", [""])[0]
    sort = params.get("sort", ["mixed"])[0]
    recent = params.get("recent", ["all"])[0]
    vendor = params.get("vendor", ["all"])[0]
    location = params.get("location", [""])[0]
    try:
        page = max(1, int(params.get("page", ["1"])[0]))
    except ValueError:
        page = 1

    # Jobs not seen in a scan within the last 3 days are considered inactive.
    where, args = [f"{SCANNED} >= julianday('now', '-{ACTIVE_DAYS} days')"], []
    if title:
        where.append("j.job_title LIKE ? ESCAPE '\\'")
        args.append(f"%{escape_like(title)}%")
    for term in (t.strip() for t in description.split(",")):
        if term:
            where.append("j.job_description LIKE ? ESCAPE '\\'")
            args.append(f"%{escape_like(term)}%")
    order = SORT_ORDERS.get(sort, SORT_ORDERS["mixed"])

    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        if location:
            condition, location_args = location_condition(location)
            where.append(condition)
            args.extend(location_args)
        # Posting date falls back to created_at; until the column exists in the
        # database, only published_date is used.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(job_postings)")}
        posted = "NULLIF(j.published_date, '')"
        if "created_at" in columns:
            posted = f"COALESCE({posted}, j.created_at)"
        if recent == "today":
            where.append(f"date({posted}, 'localtime') = date('now', 'localtime')")
        elif recent in RECENT_DAYS:
            where.append(f"julianday({posted}) >= julianday('now', '-{RECENT_DAYS[recent]} days')")
        if vendor != "all":
            ids = [r[0] for r in conn.execute(
                """SELECT s.company_id FROM sources s
                   JOIN (SELECT MAX(source_id) AS sid FROM sources GROUP BY company_id) m
                     ON s.source_id = m.sid
                   WHERE s.ats_vendor = ?""",
                (vendor,),
            )]
            where.append(f"j.company_id IN ({','.join(str(int(i)) for i in ids) or 'NULL'})")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        total = conn.execute(f"SELECT COUNT(*) FROM job_postings j {clause}", args).fetchone()[0]
        # Page the postings first, then look up each page row's latest source;
        # joining before sorting made the unfiltered query far too slow.
        rows = conn.execute(
            f"""SELECT j.job_posting_id AS id, s.ats_vendor, j.job_title AS title, c.slug_name AS company,
                       j.published_date, j.last_scanned, j.employment_type, j.job_remote,
                       j.compensation_summary, j.job_url, j.job_description AS description
                FROM (SELECT j.job_posting_id AS pid FROM job_postings j {clause}
                      ORDER BY {order}, j.job_posting_id DESC LIMIT ? OFFSET ?) p
                JOIN job_postings j ON j.job_posting_id = p.pid
                LEFT JOIN companies c ON c.company_id = j.company_id
                LEFT JOIN sources s ON s.source_id =
                     (SELECT MAX(source_id) FROM sources WHERE company_id = j.company_id)
                ORDER BY {order}, j.job_posting_id DESC""",
            args + [PAGE_SIZE, (page - 1) * PAGE_SIZE],
        ).fetchall()
        jobs = [dict(row) for row in rows]
        has_locations = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='locations'"
        ).fetchone()
        if has_locations and jobs:
            ids = [job["id"] for job in jobs]
            location_columns = {row["name"] for row in conn.execute("PRAGMA table_info(locations)")}
            remote = "is_remote" if "is_remote" in location_columns else "0 AS is_remote"
            hybrid = "is_hybrid" if "is_hybrid" in location_columns else "0 AS is_hybrid"
            location_rows = conn.execute(
                f"""SELECT DISTINCT job_posting_id, city_name, state_abbv, country, {remote}, {hybrid}
                    FROM locations WHERE job_posting_id IN ({','.join('?' for _ in ids)})
                    ORDER BY country, state_abbv, city_name""", ids
            ).fetchall()
            by_job = {}
            for row in location_rows:
                by_job.setdefault(row["job_posting_id"], []).append({
                    name: row[name] for name in ("city_name", "state_abbv", "country", "is_remote", "is_hybrid")
                })
            for job in jobs:
                job["locations"] = by_job.get(job["id"], [])
        else:
            for job in jobs:
                job["locations"] = []
    return {
        "total": total,
        "page": page,
        "pages": max(1, -(-total // PAGE_SIZE)),
        "jobs": jobs,
    }


_match_sessions = {}  # search inputs -> MatchSession, least recently used first
_match_builds = {}  # search inputs -> state of a step-1 ranking that is still running
_match_lock = threading.Lock()
_posting_vectors = {}  # posting id -> float16 embedding of its full description, oldest first
_posting_vectors_lock = threading.Lock()
_posting_embed_lock = threading.Lock()  # one embedding job at a time so windows do not compete for the CPU


def run_posting_embedding_worker(descriptions, on_progress):
    import numpy as np

    threads = os.environ.get("RESUME_MATCHER_EMBED_THREADS", str(min(12, os.cpu_count() or 4)))
    env = os.environ.copy()
    env.update(
        HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", RESUME_MATCHER_EMBED_THREADS=threads,
        OMP_NUM_THREADS=threads, OPENBLAS_NUM_THREADS=threads,
    )
    python = os.environ.get("JOB_MATRIX_PYTHON") or title_model_python()
    process = subprocess.Popen(
        [python, str(CLUSTER_SCRIPT), "posting-embeddings"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    output = []
    reader = threading.Thread(target=lambda: output.append(process.stdout.read()), daemon=True)
    reader.start()

    def feed():
        try:
            process.stdin.write(json.dumps(descriptions).encode())
            process.stdin.close()
        except OSError:
            pass

    threading.Thread(target=feed, daemon=True).start()
    messages = []
    for line in process.stderr:
        text = line.decode("utf-8", errors="replace").strip()
        if text.startswith("progress "):
            on_progress(int(text.split()[1]))
        elif text:
            messages.append(text)
    process.wait()
    reader.join()
    if process.returncode:
        raise OSError(f"Could not embed postings: {chr(10).join(messages)[-1500:]}")
    try:
        vectors = np.load(io.BytesIO(output[0]), allow_pickle=False)
    except (ValueError, EOFError, IndexError) as error:
        raise OSError("The posting embedding worker returned invalid data.") from error
    if vectors.shape != (len(descriptions), vectors.shape[-1]) or not np.isfinite(vectors).all():
        raise OSError("The posting embedding worker returned invalid embeddings.")
    return vectors


class MatchSession:
    """Step 1 ranking for one set of search inputs, plus posting-level scores filled in window by window."""

    def __init__(self):
        self.cond = threading.Condition()
        self.window_state = {}
        self.last_used = time.time()
        self.members = {}

    # ---- step 1 -------------------------------------------------------------------------------
    @classmethod
    def build(cls, profile, location, group_duplicates):
        import numpy as np

        self = cls()
        self.profile = profile
        self.activities = activities = profile.get("activities", [])
        titles = list(dict.fromkeys(
            title for title in (
                [entry["title"] for entry in profile["experiences"]] + [entry["role"] for entry in activities]
            ) if title.strip()
        ))
        where, args = "", []
        if location:
            condition, args = location_condition(location)
            where = f"WHERE {condition}"
        degree_columns = [degree_parser.DEGREE_COLUMNS[level] for level in degree_parser.DEGREE_LEVELS]
        with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            has_metadata = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_posting_metadata'"
            ).fetchone()
            if has_metadata:
                select = ", ".join(f"COALESCE(m.{column}, 0)" for column in degree_columns) + ", m.job_posting_id IS NULL"
                join = "LEFT JOIN job_posting_metadata m ON m.job_posting_id = j.job_posting_id"
            else:
                select = ", ".join("0" for _ in degree_columns) + ", 1"
                join = ""
            rows = conn.execute(
                f"SELECT j.job_posting_id, j.job_title, {select}, j.company_id FROM job_postings j {join} {where}", args
            ).fetchall()
            total = self.total = len(rows)
            if not rows:
                self.groups_total = 0
                return self
            lookup, vectors = load_title_index()
            indexes = []
            missing = set()
            for row in rows:
                title = row["job_title"]
                if not title or not title.strip():
                    indexes.append(-1)
                elif title not in lookup:
                    missing.add(title)
                    indexes.append(-1)
                else:
                    indexes.append(lookup[title])
            if missing:
                raise TitleIndexUnavailable(
                    f"Title index is missing {len(missing):,} titles in this search. Update the title index."
                )
            if titles:
                title_scores, title_best, exact = score_title_index(titles, vectors)
            else:
                title_scores = np.zeros(len(vectors), dtype=np.float32)
                title_best, exact = np.zeros(len(vectors), dtype=np.int32), []
            store = self.store = matrix_store()
            positions, estimated, link_nodes, link_weights = cluster_title_positions(store, vectors)
            self.anchors = self.cluster = self.cluster_best = self.cluster_distance = None
            if profile["experiences"]:
                self.anchors = cluster_anchors(conn, profile, titles, exact, lookup, positions, store)
                self.cluster, self.cluster_best, self.cluster_distance = anchor_scores(self.anchors, positions, store)
            self.activity_vectors = self.activity = self.activity_best = None
            if activities:
                self.activity, self.activity_best = activity_scores(activities, link_nodes, link_weights, store)
                self.activity_vectors = activity_vectors(activities)
        self.titles, self.title_scores, self.title_best, self.title_estimated = titles, title_scores, title_best, estimated
        self.scale = distance_scale(store)
        self.work_weight = WORK_WEIGHT + (ACTIVITY_WEIGHT if self.activity is None else 0.0)
        self.activity_weight = ACTIVITY_WEIGHT + (WORK_WEIGHT if self.cluster is None else 0.0)
        self.title_indexes = title_indexes = np.asarray(indexes, dtype=np.int64)
        valid = title_indexes >= 0
        self.mentions = np.asarray([tuple(row)[2:2 + len(degree_columns)] for row in rows], dtype=np.int8)
        self.unparsed = int(sum(row[2 + len(degree_columns)] for row in rows))
        self.held, self.implied = degree_parser.degree_credit(profile.get("education"))
        held_columns = [degree_parser.DEGREE_LEVELS.index(level) for level in self.held]
        implied_columns = [degree_parser.DEGREE_LEVELS.index(level) for level in self.implied]
        if held_columns:
            share = self.mentions[:, held_columns].sum(axis=1) / len(held_columns)
            implied_hit = (
                self.mentions[:, implied_columns].any(axis=1) if implied_columns else np.zeros(total, dtype=bool)
            )
            self.qualification = np.where(share > 0, share, 0.5 * implied_hit).astype(np.float32)
        else:
            self.qualification = np.zeros(total, dtype=np.float32)
        row_scores = np.full(total, -np.inf, dtype=np.float32)
        row_scores[valid] = (
            TITLE_WEIGHT * np.clip(title_scores[title_indexes[valid]], -1, 1)
            + QUALIFICATION_WEIGHT * self.qualification[valid]
        )
        if self.cluster is not None:
            row_scores[valid] += self.work_weight * self.cluster[title_indexes[valid]]
        if self.activity is not None:
            row_scores[valid] += self.activity_weight * self.activity[title_indexes[valid]]
        self.ids = ids = np.asarray([row["job_posting_id"] for row in rows], dtype=np.int64)
        order = np.lexsort((-ids, -row_scores))
        self.group_ids = None
        if group_duplicates:
            # Postings from one company with the same title collapse into one result.
            seen = {}
            company_column = 2 + len(degree_columns) + 1
            self.group_ids = group_ids = np.fromiter(
                (
                    seen.setdefault(
                        (row[company_column], row["job_title"].strip().lower())
                        if row["job_title"].strip() else row["job_posting_id"], len(seen),
                    )
                    for row in rows
                ),
                dtype=np.int64, count=total,
            )
            _, first = np.unique(group_ids[order], return_index=True)
            self.leaders = order[np.sort(first)]
            sizes = np.bincount(group_ids)[group_ids[self.leaders]]
        else:
            self.leaders = order
            sizes = np.ones(len(order), dtype=np.int64)
        self.groups_total = len(self.leaders)
        # Windows hold about WINDOW_SIZE postings; a group stays whole in the window where it first appears.
        starts, first_leader, self.leader_window = np.unique(
            (np.cumsum(sizes) - sizes) // WINDOW_SIZE, return_index=True, return_inverse=True,
        )
        bounds = list(first_leader) + [self.groups_total]
        self.windows = [(int(bounds[i]), int(bounds[i + 1])) for i in range(len(first_leader))]
        self.final = row_scores.copy()
        self.scored = np.zeros(total, dtype=bool)
        self.post_work = np.zeros(total, dtype=np.float32)
        self.post_work_best = np.zeros(total, dtype=np.int32)
        self.post_work_distance = np.zeros(total, dtype=np.float32)
        self.post_activity = np.zeros(total, dtype=np.float32)
        self.post_activity_best = np.zeros(total, dtype=np.int32)
        return self

    # ---- step 2: windows ----------------------------------------------------------------------
    def start_window(self, window):
        """Begin scoring a window in the background unless it is already running or finished."""
        with self.cond:
            if window in self.window_state:
                return
            self.window_state[window] = {"status": "running", "done": 0, "total": 0, "error": None}
        threading.Thread(target=self._run_window, args=(window,), daemon=True).start()

    def _run_window(self, window):
        state = self.window_state[window]
        try:
            with _posting_embed_lock:
                self._score_window(window, state)
            state["status"] = "done"
        except Exception as error:
            state["error"] = error
            state["status"] = "error"
        with self.cond:
            self.cond.notify_all()

    def wait_for(self, windows, timeout):
        """Block until the windows are scored. False on timeout; a failed window raises its error."""
        deadline = time.time() + timeout
        for window in windows:
            self.start_window(window)
        with self.cond:
            while True:
                failed = next((w for w in windows if self.window_state[w]["status"] == "error"), None)
                if failed is not None:
                    error = self.window_state.pop(failed)["error"]
                    raise error
                if all(self.window_state[w]["status"] == "done" for w in windows):
                    return True
                remaining = deadline - time.time()
                if remaining <= 0:
                    return False
                self.cond.wait(min(remaining, 1.0))

    def progress(self, windows):
        window = next((w for w in windows if self.window_state[w]["status"] != "done"), windows[0])
        state = self.window_state[window]
        return {
            "window": window + 1, "windows": len(self.windows),
            "done": state["done"], "total": state["total"],
            "first_rank": sum(e - s for s, e in self.windows[:window]) + 1,
        }

    def _posting_vectors(self, positions, state):
        """Full-description embeddings for the given postings; cached by posting id."""
        import numpy as np

        ids = [int(self.ids[p]) for p in positions]
        with _posting_vectors_lock:
            missing = [i for i in ids if i not in _posting_vectors]
        if missing:
            descriptions = {}
            with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
                for start in range(0, len(missing), 500):
                    chunk = missing[start:start + 500]
                    descriptions.update(conn.execute(
                        f"SELECT job_posting_id, job_description FROM job_postings WHERE job_posting_id IN ({','.join('?' for _ in chunk)})",
                        chunk,
                    ))
            texts = [(i, text) for i, text in descriptions.items() if isinstance(text, str) and text.strip()]
            state["total"] = len(texts)
            if texts:
                vectors = run_posting_embedding_worker(
                    [text for _, text in texts], lambda done: state.update(done=done),
                )
                vectors = (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).astype(np.float16)
                with _posting_vectors_lock:
                    for (posting_id, _), vector in zip(texts, vectors):
                        _posting_vectors[posting_id] = vector
                    while len(_posting_vectors) > POSTING_VECTOR_CACHE_LIMIT:
                        _posting_vectors.pop(next(iter(_posting_vectors)))
        with _posting_vectors_lock:
            found = [_posting_vectors.get(i) for i in ids]
        has = np.asarray([vector is not None for vector in found], dtype=bool)
        if not has.any():
            return has, np.empty((0, 0), dtype=np.float32)
        matrix = np.stack([vector for vector in found if vector is not None]).astype(np.float32)
        return has, matrix / np.linalg.norm(matrix, axis=1, keepdims=True)

    def _score_window(self, window, state):
        import numpy as np

        start, end = self.windows[window]
        leaders = self.leaders[start:end]
        if self.group_ids is not None:
            positions = np.flatnonzero(np.isin(self.group_ids, self.group_ids[leaders]))
        else:
            positions = np.sort(leaders)
        eligible = positions[self.title_indexes[positions] >= 0]
        has, vectors = self._posting_vectors(eligible, state)
        scored = eligible[has]
        if len(scored):
            indexes = self.title_indexes[scored]
            score = (
                TITLE_WEIGHT * np.clip(self.title_scores[indexes], -1, 1)
                + QUALIFICATION_WEIGHT * self.qualification[scored]
            )
            if self.anchors is not None:
                folder = str(CLUSTER_SCRIPT.parent)
                if folder not in sys.path:
                    sys.path.insert(0, folder)
                from cluster_matching import interpolate_positions
                placed = interpolate_positions(vectors, self.store._embeddings, self.store.pos)
                distances = np.stack([np.linalg.norm(placed - anchor, axis=1) for anchor in self.anchors])
                work, work_best = soft_max_blend(1.0 / (1.0 + distances / self.scale))
                self.post_work[scored], self.post_work_best[scored] = work, work_best
                self.post_work_distance[scored] = np.take_along_axis(distances, work_best[None, :], axis=0)[0]
                score += self.work_weight * work
            if self.activity_vectors is not None:
                similarity = self.activity_vectors @ vectors.T
                similarity = np.clip(
                    (similarity - POSTING_ACTIVITY_FLOOR) / (POSTING_ACTIVITY_CEILING - POSTING_ACTIVITY_FLOOR), 0, 1,
                )
                activity, activity_best = soft_max_blend(similarity.astype(np.float32))
                self.post_activity[scored], self.post_activity_best[scored] = activity, activity_best
                score += self.activity_weight * activity
            self.final[scored] = score
            self.scored[scored] = True
        # Re-sort inside the window only; earlier windows are never touched.
        by_score = positions[np.lexsort((-self.ids[positions], -self.final[positions]))]
        if self.group_ids is None:
            new_leaders = by_score
        else:
            members = {}
            for position in by_score:
                members.setdefault(int(self.group_ids[position]), []).append(int(position))
            new_leaders = np.asarray([group[0] for group in members.values()], dtype=self.leaders.dtype)
            self.members.update(members)
        self.leaders[start:end] = new_leaders

    # ---- serving pages ------------------------------------------------------------------------
    def page(self, page):
        pages = max(1, -(-self.groups_total // PAGE_SIZE))
        page = min(page, pages)
        jobs = self.jobs(self.leaders[(page - 1) * PAGE_SIZE:page * PAGE_SIZE])
        return {
            "total": self.groups_total, "total_postings": self.total, "page": page, "pages": pages, "jobs": jobs,
            "unparsed_degrees": self.unparsed,
            "windows": {
                "size": WINDOW_SIZE, "count": len(self.windows),
                "scored": sum(state["status"] == "done" for state in self.window_state.values()),
                "scoring_next": any(state["status"] == "running" for state in self.window_state.values()),
            },
        }

    def jobs(self, chosen):
        """Result dicts for the given leader positions, in order."""
        import numpy as np

        groups = [self.members.get(int(self.group_ids[p]), [int(p)]) if self.group_ids is not None else [int(p)] for p in chosen]
        leader_ids = [int(self.ids[p]) for p in chosen]
        selected_ids = sorted({int(self.ids[m]) for group in groups for m in group})
        placeholders = lambda values: ",".join("?" for _ in values)
        with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            by_id = {row["id"]: dict(row) for row in conn.execute(
                f"""SELECT j.job_posting_id AS id, j.job_title AS title, c.slug_name AS company,
                           j.published_date, j.last_scanned, j.employment_type, j.job_remote,
                           j.compensation_summary, j.job_url, j.job_description AS description, j.created_at, s.ats_vendor
                    FROM job_postings j LEFT JOIN companies c ON c.company_id = j.company_id
                    LEFT JOIN sources s ON s.source_id =
                        (SELECT MAX(source_id) FROM sources WHERE company_id = j.company_id)
                    WHERE j.job_posting_id IN ({placeholders(leader_ids)})""", leader_ids,
            )}
            posting_info = {}
            if self.group_ids is not None:
                for row in conn.execute(
                    f"SELECT job_posting_id, job_url, published_date, last_scanned FROM job_postings WHERE job_posting_id IN ({placeholders(selected_ids)})",
                    selected_ids,
                ):
                    posting_info[row["job_posting_id"]] = dict(row)
            locations = {}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='locations'").fetchone():
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(locations)")}
                remote = "is_remote" if "is_remote" in columns else "0 AS is_remote"
                hybrid = "is_hybrid" if "is_hybrid" in columns else "0 AS is_hybrid"
                for row in conn.execute(
                    f"""SELECT DISTINCT job_posting_id, city_name, state_abbv, country, {remote}, {hybrid}
                        FROM locations WHERE job_posting_id IN ({placeholders(selected_ids)})
                        ORDER BY country, state_abbv, city_name""", selected_ids,
                ):
                    locations.setdefault(row["job_posting_id"], []).append(
                        {field: row[field] for field in ("city_name", "state_abbv", "country", "is_remote", "is_hybrid")}
                    )
        jobs = []
        for position, group in zip(chosen, groups):
            position = int(position)
            job = by_id.get(int(self.ids[position]))
            if job is None:
                continue
            index = int(self.title_indexes[position])
            valid = index >= 0
            from_posting = bool(self.scored[position])
            job["score"] = float(self.final[position]) if valid else None
            job["score_basis"] = "posting" if from_posting else "title"
            job["title_score"] = float(np.clip(self.title_scores[index], -1, 1)) if valid else None
            has_work = valid and self.cluster is not None
            has_activity = valid and self.activity is not None
            if from_posting:
                work, work_best = self.post_work[position], self.post_work_best[position]
                work_distance = self.post_work_distance[position]
                activity, activity_best = self.post_activity[position], self.post_activity_best[position]
            elif valid:
                work = self.cluster[index] if self.cluster is not None else None
                work_best = self.cluster_best[index] if self.cluster is not None else None
                work_distance = self.cluster_distance[index] if self.cluster is not None else None
                activity = self.activity[index] if self.activity is not None else None
                activity_best = self.activity_best[index] if self.activity is not None else None
            job["cluster_score"] = float(work) if has_work else None
            job["cluster_distance"] = float(work_distance) if has_work else None
            job["cluster_matched_title"] = self.profile["experiences"][int(work_best)]["title"] if has_work else None
            job["activity_score"] = float(activity) if has_activity else None
            job["activity_matched_name"] = self.activities[int(activity_best)]["name"] if has_activity else None
            job["position_estimated"] = bool(self.title_estimated[index]) if valid and not from_posting else False
            job["matched_title"] = self.titles[int(self.title_best[index])] if valid and self.titles else None
            job["qualification_score"] = float(self.qualification[position]) if valid else None
            mention = lambda level: self.mentions[position, degree_parser.DEGREE_LEVELS.index(level)]
            job["degrees_held"] = [degree_parser.DEGREE_LABELS[level] for level in self.held]
            job["degrees_matched"] = [degree_parser.DEGREE_LABELS[level] for level in self.held if mention(level)]
            job["degrees_implied_matched"] = [degree_parser.DEGREE_LABELS[level] for level in self.implied if mention(level)]
            job["degrees_mentioned"] = [degree_parser.DEGREE_LABELS[level] for level in degree_parser.DEGREE_LEVELS if mention(level)]
            job["duplicate_count"] = len(group)
            if self.group_ids is None:
                job["locations"] = locations.get(job["id"], [])
                job["postings"] = []
            else:
                job["locations"] = list({
                    json.dumps(place, sort_keys=True): place
                    for member in group for place in locations.get(int(self.ids[member]), [])
                }.values())
                job["postings"] = [
                    {**posting_info[int(self.ids[member])], "id": int(self.ids[member]),
                     "locations": locations.get(int(self.ids[member]), [])}
                    for member in group
                ] if len(group) > 1 else []
            jobs.append(job)
        return jobs


def _build_session(key, build, profile, location, group_duplicates):
    try:
        session = MatchSession.build(profile, location, group_duplicates)
        with _match_lock:
            for other in [k for k in _match_sessions if k[0] == key[0]]:
                del _match_sessions[other]  # an older version of this candidate's search is out of date
            _match_sessions[key] = session
            while len(_match_sessions) > MATCH_SESSION_LIMIT:
                del _match_sessions[next(iter(_match_sessions))]
            _match_builds.pop(key, None)
    except Exception as error:
        build["error"] = error
    build["event"].set()


def get_match_session(profile, location, group_duplicates):
    """The ranked session for these inputs, or None while step 1 is still running."""
    lookup, vectors = load_title_index()
    store = matrix_store()
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        newest = conn.execute("SELECT MAX(job_posting_id) FROM job_postings").fetchone()[0]
    key = (
        profile["id"], profile["version"], location, group_duplicates, store.version,
        _title_index_cache["stamp"], newest,
    )
    with _match_lock:
        now = time.time()
        for stale in [k for k, session in _match_sessions.items() if now - session.last_used > MATCH_SESSION_TTL]:
            del _match_sessions[stale]
        session = _match_sessions.get(key)
        if session is not None:
            session.last_used = now
            _match_sessions[key] = _match_sessions.pop(key)
            return session
        build = _match_builds.get(key)
        if build is None:
            build = _match_builds[key] = {"event": threading.Event(), "error": None}
            threading.Thread(
                target=_build_session, args=(key, build, profile, location, group_duplicates), daemon=True,
            ).start()
    build["event"].wait(MATCH_WAIT_SECONDS)
    if not build["event"].is_set():
        return None
    if build["error"] is not None:
        with _match_lock:
            _match_builds.pop(key, None)
        raise build["error"]
    with _match_lock:
        return _match_sessions.get(key)


def match_session_for(profile_id, location, group_duplicates):
    with _resume_lock:
        profile = next((item for item in load_resume_profiles() if item["id"] == profile_id), None)
    if profile is None:
        raise ValueError("Select an existing candidate profile.")
    if not profile["experiences"] and not profile.get("activities", []):
        raise ValueError("Add at least one work experience or project / activity to this profile.")
    if location:
        location_condition(location)
    return profile, get_match_session(profile, location, group_duplicates)


def export_resume_jobs(data):
    """Add the top `count` ranked jobs to the career_op database once their blocks are fully scored."""
    count = data.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= EXPORT_LIMIT:
        raise ValueError(f"Number of jobs must be a whole number from 1 to {EXPORT_LIMIT}.")
    location = data.get("location", "")
    if not isinstance(location, str):
        raise ValueError("Invalid location filter.")
    profile, session = match_session_for(str(data.get("profile", "")), location, data.get("duplicates") is not True)
    if session is None:
        return {"pending": True, "stage": "ranking", "message": "Ranking all postings against the candidate profile…"}
    count = min(count, session.groups_total)
    if not count:
        return {"added": 0, "skipped": 0, "requested": 0, "total_in_database": career_op_export.export_jobs([], profile["name"])["total_in_database"]}
    # Every block holding a top-`count` result must be scored against full descriptions before ranks are final.
    needed = sorted({int(w) for w in session.leader_window[:count]})
    if not session.wait_for(needed, MATCH_WAIT_SECONDS):
        return {"pending": True, "stage": "scoring", **session.progress(needed)}
    jobs = session.jobs(session.leaders[:count])
    return {**career_op_export.export_jobs(jobs, profile["name"]), "requested": count}


def match_resume_jobs(params):
    profile_id = params.get("profile", [""])[0]
    try:
        page = max(1, int(params.get("page", ["1"])[0]))
    except ValueError as error:
        raise ValueError("Page must be a positive number.") from error
    group_duplicates = params.get("duplicates", ["0"])[0] != "1"
    location = params.get("location", [""])[0]
    _, session = match_session_for(profile_id, location, group_duplicates)
    if session is None:
        return {"pending": True, "stage": "ranking", "message": "Ranking all postings against the candidate profile…"}
    if not session.groups_total:
        return {"total": 0, "total_postings": 0, "page": 1, "pages": 1, "jobs": []}
    pages = max(1, -(-session.groups_total // PAGE_SIZE))
    page = min(page, pages)
    start = (page - 1) * PAGE_SIZE
    stop = min(start + PAGE_SIZE, session.groups_total)
    needed = sorted({int(w) for w in session.leader_window[start:stop]})
    if not session.wait_for(needed, MATCH_WAIT_SECONDS):
        return {"pending": True, "stage": "scoring", **session.progress(needed)}
    last = needed[-1]
    if last + 1 < len(session.windows) and session.windows[last][1] - stop <= PREFETCH_MARGIN:
        session.start_window(last + 1)
    return session.page(page)


class Handler(BaseHTTPRequestHandler):
    def resume_local_host(self):
        host = self.headers.get("Host", "")
        try:
            return urlparse(f"http://{host}").hostname in ("127.0.0.1", "localhost")
        except ValueError:
            return False

    def send_bytes(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store" if urlparse(self.path).path.startswith("/api/resume-") else "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            self.send_bytes(200, (WEBSITE_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/analyst":
            self.send_bytes(200, (WEBSITE_DIR / "analyst.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/matrix":
            self.send_bytes(200, (WEBSITE_DIR / "matrix.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/profile-creation":
            self.send_bytes(200, (WEBSITE_DIR / "resume_matcher.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/resume-matcher":
            self.send_bytes(200, (WEBSITE_DIR / "match_jobs.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/static/match_jobs.js":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "match_jobs.js").read_bytes(), "text/javascript")
        elif url.path == "/static/location_picker.js":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "location_picker.js").read_bytes(), "text/javascript")
        elif url.path == "/static/resume_matcher.js":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "resume_matcher.js").read_bytes(), "text/javascript")
        elif url.path == "/static/resume_matcher.css":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "resume_matcher.css").read_bytes(), "text/css")
        elif url.path == "/api/resume-profiles":
            try:
                if not self.resume_local_host():
                    raise ValueError("Candidate profiles are available only on localhost.")
                with _resume_lock:
                    body = json.dumps({"profiles": load_resume_profiles()}).encode()
                self.send_bytes(200, body, "application/json")
            except ValueError as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except OSError as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path in ("/api/resume-matches", "/api/resume-index-status"):
            try:
                if not self.resume_local_host():
                    raise ValueError("Resume matching is available only on localhost.")
                data = (match_resume_jobs(parse_qs(url.query)) if url.path == "/api/resume-matches"
                        else title_index_status())
                self.send_bytes(200, json.dumps(data).encode(), "application/json")
            except ValueError as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except TitleIndexUnavailable as error:
                self.send_bytes(409, json.dumps({"error": str(error)}).encode(), "application/json")
            except (OSError, sqlite3.Error) as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/static/matrix.js":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "matrix.js").read_bytes(), "text/javascript")
        elif url.path == "/static/matrix.css":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "matrix.css").read_bytes(), "text/css")
        elif url.path.startswith("/api/matrix/"):
            try:
                body = json.dumps(matrix_api(url.path, parse_qs(url.query)), separators=(",", ":")).encode()
                self.send_bytes(200, body, "application/json")
            except ValueError as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except MatrixStale as error:
                self.send_bytes(409, json.dumps({"error": str(error), "stale": True}).encode(), "application/json")
            except FileNotFoundError as error:
                self.send_bytes(503, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/static/analyst.js":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "analyst.js").read_bytes(), "text/javascript")
        elif url.path == "/api/ats-stats":
            try:
                self.send_bytes(200, json.dumps(ats_stats()).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/ats-timeline":
            try:
                self.send_bytes(200, json.dumps(posting_timeline()).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/top-cities":
            try:
                self.send_bytes(200, json.dumps(top_cities()).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/top-us-states":
            try:
                self.send_bytes(200, json.dumps(top_us_states()).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/top-countries":
            try:
                self.send_bytes(200, json.dumps(top_countries()).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/location-options":
            try:
                self.send_bytes(200, json.dumps(location_options()).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/static/styles.css":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "styles.css").read_bytes(), "text/css")
        elif url.path == "/static/app.js":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "app.js").read_bytes(), "text/javascript")
        elif url.path == "/api/jobs":
            try:
                body = json.dumps(search_jobs(parse_qs(url.query))).encode()
                self.send_bytes(200, body, "application/json")
            except ValueError as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/bookmarks":
            self.send_bytes(200, (WEBSITE_DIR / "bookmarks.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/static/bookmarks.js":
            self.send_bytes(200, (WEBSITE_DIR / "static" / "bookmarks.js").read_bytes(), "text/javascript")
        elif url.path == "/api/bookmarks":
            try:
                params = parse_qs(url.query)
                session = params.get("session", [""])[0]
                if not session:
                    raise ValueError("session parameter required")
                try:
                    page = max(1, int(params.get("page", ["1"])[0]))
                except ValueError:
                    page = 1
                body = json.dumps(get_bookmarks(session, page)).encode()
                self.send_bytes(200, body, "application/json")
            except ValueError as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/bookmark-add":
            self._handle_bookmark_request("add")
        elif url.path == "/api/bookmark-remove":
            self._handle_bookmark_request("remove")
        elif url.path == "/api/bookmark-check":
            try:
                params = parse_qs(url.query)
                session = params.get("session", [""])[0]
                job_id = params.get("job_id", [""])[0]
                if not session or not job_id:
                    raise ValueError("session and job_id parameters required")
                job_id = int(job_id)
                body = json.dumps(is_bookmarked(session, job_id)).encode()
                self.send_bytes(200, body, "application/json")
            except (ValueError, IndexError) as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        else:
            self.send_bytes(404, b"Not found", "text/plain")
    
    def _handle_bookmark_request(self, action):
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode()
            data = json.loads(body)
            session = data.get("session_id")
            job_id = data.get("job_id")
            if not session or not job_id:
                raise ValueError("session_id and job_id required")
            job_id = int(job_id)
            if action == "add":
                result = add_bookmark(session, job_id)
            else:
                result = remove_bookmark(session, job_id)
            self.send_bytes(200, json.dumps(result).encode(), "application/json")
        except (ValueError, KeyError) as error:
            self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
        except sqlite3.Error as error:
            self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
    
    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/api/resume-index-build":
            try:
                if not self.resume_local_host():
                    raise ValueError("Resume matching is available only on localhost.")
                origin = self.headers.get("Origin")
                if origin and origin != f"http://{self.headers.get('Host')}":
                    raise ValueError("Requests must originate from this website.")
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Content-Type must be application/json.")
                self.send_bytes(200, json.dumps(start_title_index()).encode(), "application/json")
            except ValueError as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except OSError as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/resume-export":
            try:
                if not self.resume_local_host():
                    raise ValueError("Resume matching is available only on localhost.")
                origin = self.headers.get("Origin")
                if origin and origin != f"http://{self.headers.get('Host')}":
                    raise ValueError("Requests must originate from this website.")
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Content-Type must be application/json.")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 64 * 1024:
                    raise ValueError("Request body must be between 1 byte and 64 KB.")
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Request body must be a JSON object.")
                self.send_bytes(200, json.dumps(export_resume_jobs(data)).encode(), "application/json")
            except (ValueError, UnicodeDecodeError) as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except TitleIndexUnavailable as error:
                self.send_bytes(409, json.dumps({"error": str(error)}).encode(), "application/json")
            except (OSError, sqlite3.Error) as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/resume-profiles":
            try:
                if not self.resume_local_host():
                    raise ValueError("Candidate profiles are available only on localhost.")
                origin = self.headers.get("Origin")
                if origin and origin != f"http://{self.headers.get('Host')}":
                    raise ValueError("Requests must originate from this website.")
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Content-Type must be application/json.")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024 * 1024:
                    raise ValueError("Request body must be between 1 byte and 1 MB.")
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                body = json.dumps(change_resume_profile(data)).encode()
                self.send_bytes(200, body, "application/json")
            except (ValueError, UnicodeDecodeError) as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except ResumeConflict as error:
                self.send_bytes(409, json.dumps({"error": str(error)}).encode(), "application/json")
            except OSError as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        elif url.path == "/api/bookmark-add":
            self._handle_bookmark_request("add")
        elif url.path == "/api/bookmark-remove":
            self._handle_bookmark_request("remove")
        elif url.path == "/api/bookmarks-clear":
            try:
                content_length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(content_length).decode()
                data = json.loads(body)
                session = data.get("session_id")
                if not session:
                    raise ValueError("session_id required")
                with sqlite3.connect(DATABASE_PATH) as conn:
                    conn.execute("DELETE FROM bookmarks WHERE session_id = ?", (session,))
                    conn.commit()
                self.send_bytes(200, json.dumps({"success": True, "message": "All bookmarks cleared"}).encode(), "application/json")
            except (ValueError, KeyError) as error:
                self.send_bytes(400, json.dumps({"error": str(error)}).encode(), "application/json")
            except sqlite3.Error as error:
                self.send_bytes(500, json.dumps({"error": str(error)}).encode(), "application/json")
        else:
            self.send_bytes(404, b"Not found", "text/plain")


if __name__ == "__main__":
    print("Serving on http://127.0.0.1:5000/")
    ThreadingHTTPServer(("127.0.0.1", 5000), Handler).serve_forever()
