"""Touring-screening orchestration across stations with local titles.

A tour (巡映单) lists stations. Each station searches the shared catalog with
its own localized title and region/window. Selection keeps only caption
revisions that *every* station can hit and that *every* station's whole
screening window is covered by a single active grant; common revisions are
ranked by the relevance score of the worst station.

The first successful station confirmation pins the chosen ``(asset,
revision)`` for the whole tour. Before that lock, a confirmation re-runs the
site-wide selection whenever the persisted choice is stale (in particular when
the chosen revision lost its authorization). After the lock the revision never
moves: new publications are ignored and a station without coverage is
remediated by recording another permission for the same pinned revision
(同版补证).

Each station confirmation owns one durable credential (a ``clearance`` row plus
a ``tour_credential`` mapping). Retries return the same credential; the stored
quote is the original evidence and stays immutable, while its live status is
recomputed so revocation disables the credential immediately.
"""
import json
import re

from . import catalog, retrieval, rights

TOUR_ID_MAX = 64
STATION_ID_MAX = 32
RECEIPT_MAX = 120
MAX_STATIONS = 20
STATION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,32}\Z")

DDL = (
    """CREATE TABLE IF NOT EXISTS tour(
        tour_id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        purpose TEXT NOT NULL,
        subtitle TEXT,
        window_start TEXT,
        window_end TEXT,
        quality_floor INTEGER NOT NULL DEFAULT 0,
        plan_epoch INTEGER NOT NULL DEFAULT 0,
        plan_json TEXT,
        selected_asset TEXT,
        selected_revision INTEGER,
        worst_score REAL,
        locked_station_id TEXT,
        locked_at TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS tour_station(
        tour_id TEXT NOT NULL REFERENCES tour(tour_id) ON DELETE CASCADE,
        station_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        region TEXT NOT NULL,
        purpose TEXT NOT NULL,
        start TEXT NOT NULL,
        end TEXT NOT NULL,
        query TEXT NOT NULL,
        locale TEXT NOT NULL,
        fallback_locale TEXT,
        subtitle TEXT,
        quality_floor INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(tour_id, station_id)
    )""",
    """CREATE TABLE IF NOT EXISTS tour_credential(
        tour_id TEXT NOT NULL REFERENCES tour(tour_id) ON DELETE CASCADE,
        station_id TEXT NOT NULL,
        receipt TEXT NOT NULL UNIQUE,
        asset TEXT NOT NULL,
        revision INTEGER NOT NULL,
        grant_id TEXT NOT NULL,
        grant_version INTEGER NOT NULL,
        title TEXT NOT NULL,
        region TEXT NOT NULL,
        purpose TEXT NOT NULL,
        start TEXT NOT NULL,
        end TEXT NOT NULL,
        issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(tour_id, station_id),
        FOREIGN KEY(asset,revision) REFERENCES caption_revision(asset,revision),
        FOREIGN KEY(grant_id,grant_version) REFERENCES permission(grant_id,version)
    )""",
)


def configure(db):
    for definition in DDL:
        db.execute(definition)


def deterministic_receipt(tour_id, station_id):
    return f"tour:{tour_id}:{station_id}"


def _window(start_value, end_value, default_start=None, default_end=None):
    start = rights.day(start_value) if start_value is not None else default_start
    end = rights.day(end_value) if end_value is not None else default_end
    if start is None or end is None:
        raise ValueError("Every station needs a screening window (start and end)")
    if end <= start or (end - start).days > 365:
        raise ValueError("Screening window must be 1–365 days with end after start")
    return start, end


def _quality_floor(value):
    floor = 0 if value is None else value
    if type(floor) is not int or not 0 <= floor <= 100:
        raise ValueError("Quality floor must be 0–100")
    return floor


def parse_station(raw, position, defaults):
    """Validate one station declaration and resolve tour-level defaults."""
    if not isinstance(raw, dict):
        raise ValueError("Each station must be a JSON object")
    station_id = catalog.text(raw["station_id"], STATION_ID_MAX)
    if not STATION_ID_RE.fullmatch(station_id):
        raise ValueError("Station id must use 1–32 letters, digits or ._:- characters")
    region = rights.region(raw["region"])
    purpose = rights.purpose(raw.get("purpose", defaults["purpose"]))
    start, end = _window(raw.get("start"), raw.get("end"),
                         defaults["start"], defaults["end"])
    query = catalog.text(raw["query"], 160)
    locale = catalog.locale(raw.get("locale", "en"))
    fallback = catalog.locale(raw["fallback_locale"]) if raw.get("fallback_locale") else None
    subtitle_raw = raw.get("subtitle", defaults["subtitle"])
    subtitle = catalog.locale(subtitle_raw) if subtitle_raw else None
    quality_floor = _quality_floor(raw.get("quality_floor", defaults["quality_floor"]))
    return {
        "station_id": station_id,
        "position": position,
        "region": region,
        "purpose": purpose,
        "start": str(start),
        "end": str(end),
        "query": query,
        "locale": locale,
        "fallback_locale": fallback,
        "subtitle": subtitle,
        "quality_floor": quality_floor,
    }


def parse_tour_defaults(data):
    tour_id = catalog.text(data["tour_id"], TOUR_ID_MAX)
    purpose = rights.purpose(data.get("purpose", "screening"))
    subtitle = catalog.locale(data["subtitle"]) if data.get("subtitle") else None
    start, end = _window(data.get("start"), data.get("end")) if (
        data.get("start") is not None or data.get("end") is not None) else (None, None)
    if (start is None) != (end is None):
        raise ValueError("Tour default window needs both start and end")
    quality_floor = _quality_floor(data.get("quality_floor", 0))
    return tour_id, {"purpose": purpose, "subtitle": subtitle,
                     "start": start, "end": end, "quality_floor": quality_floor}


def get_tour_row(db, tour_id):
    tour_id = catalog.text(tour_id, TOUR_ID_MAX)
    row = db.execute("SELECT * FROM tour WHERE tour_id=?", (tour_id,)).fetchone()
    if row is None:
        raise ValueError(f"Tour {tour_id} is unknown")
    return row


def list_stations(db, tour_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM tour_station WHERE tour_id=? ORDER BY position, station_id",
        (catalog.text(tour_id, TOUR_ID_MAX),),
    )]


def build_request(station):
    """Build the retrieval request for one station's local-title search."""
    return retrieval.Request.parse({
        "query": station["query"],
        "locale": station["locale"],
        "fallback_locale": station["fallback_locale"],
        "subtitle": station["subtitle"],
        "region": station["region"],
        "purpose": station["purpose"],
        "start": station["start"],
        "end": station["end"],
        "limit": 50,
        "quality_floor": station["quality_floor"],
    })


def weighted_score(quality, hit):
    return round(hit.score * (0.85 + quality / 500), 6)


def station_hit_map(db, station):
    request = build_request(station)
    _, hits = retrieval.candidate_titles(db, request)
    return request, hits


def coverage_for(db, asset, revision, station):
    """Return the single grant covering the station's whole window, or None."""
    start = rights.day(station["start"])
    end = rights.day(station["end"])
    grants = rights.matching(db, asset, revision, station["region"],
                             station["purpose"], start, end)
    if grants:
        return grants[0].details(), "authorized"
    reason = rights.decision(db, asset, revision, station["region"],
                             station["purpose"], start, end)["reason"]
    return None, reason


def analyze_selection(db, stations):
    """Find the common revision all stations hit and can license.

    Returns ranked feasible candidates (worst-station relevance first) and a
    flat diagnostics list explaining every blocked (station, revision) pair.
    """
    reports = []
    for station in stations:
        request, hits = station_hit_map(db, station)
        reports.append({"station": station, "request": request, "hits": hits})

    common_assets = set(reports[0]["hits"]) if reports else set()
    for report in reports[1:]:
        common_assets &= set(report["hits"])

    candidates = []
    diagnostics = []
    for report in reports:
        if not report["hits"]:
            diagnostics.append({"station_id": report["station"]["station_id"],
                                "asset": None, "revision": None,
                                "reason": "no_text_match"})

    for asset in sorted(common_assets):
        revision = catalog.revision_record(db, asset)
        if revision is None:
            continue
        station_evidence = []
        feasible = True
        worst_score = None
        for report in reports:
            station = report["station"]
            _, hit = report["hits"][asset]
            score = weighted_score(revision.quality, hit)
            authorization, reason = coverage_for(
                db, asset, revision.revision, station)
            if authorization is None:
                feasible = False
                diagnostics.append({
                    "station_id": station["station_id"], "asset": asset,
                    "revision": revision.revision, "reason": reason,
                })
            worst_score = score if worst_score is None else min(worst_score, score)
            station_evidence.append({
                "station_id": station["station_id"],
                "score": score,
                "matched": {
                    "locale": hit.locale,
                    "title": hit.title,
                    "matched_terms": list(hit.match_terms),
                },
                # ``evidence`` mirrors the search-candidate vocabulary.
                "evidence": {
                    "locale": hit.locale,
                    "title": hit.title,
                    "matched": list(hit.match_terms),
                    "score": score,
                },
                "authorization": authorization,
                "permission": authorization,
                "authorization_reason": reason,
            })
        candidate = {
            "asset": asset,
            "revision": revision.revision,
            "quality": revision.quality,
            "tour_score": worst_score,
            "stations": station_evidence,
        }
        if feasible:
            candidates.append(candidate)

    candidates.sort(key=lambda item: (-item["tour_score"], -item["quality"], item["asset"]))
    return candidates, diagnostics, reports


def persist_plan(db, row, candidates, diagnostics):
    """Store the latest site-wide selection round and return (epoch, choice)."""
    epoch = (row["plan_epoch"] or 0) + 1
    if candidates:
        choice = candidates[0]
        status = "selected"
        selected_asset = choice["asset"]
        selected_revision = choice["revision"]
        worst_score = choice["tour_score"]
    else:
        choice = None
        status = "blocked"
        selected_asset = None
        selected_revision = None
        worst_score = None
    snapshot = {"epoch": epoch, "ranking": candidates, "diagnostics": diagnostics}
    db.execute(
        """UPDATE tour SET status=?, plan_epoch=?, plan_json=?,
               selected_asset=?, selected_revision=?, worst_score=?,
               updated_at=CURRENT_TIMESTAMP WHERE tour_id=?""",
        (status, epoch, json.dumps(snapshot, ensure_ascii=False),
         selected_asset, selected_revision, worst_score, row["tour_id"]),
    )
    return epoch, choice


def credential_status(db, receipt):
    """Live status of an issued credential: the original quote is retained."""
    item = db.execute("SELECT * FROM clearance WHERE receipt=?", (receipt,)).fetchone()
    if item is None:
        return None
    grants = rights.matching(db, item["asset"], item["revision"], item["region"],
                             item["purpose"], rights.day(item["start"]),
                             rights.day(item["end"]))
    still_basis = any(
        grant.grant_id == item["grant_id"] and grant.version == item["grant_version"]
        for grant in grants
    )
    basis_row = db.execute(
        "SELECT * FROM permission WHERE grant_id=? AND version=?",
        (item["grant_id"], item["grant_version"]),
    ).fetchone()
    basis = rights.Permission(*tuple(basis_row)).details() if basis_row else None
    if still_basis:
        status, reason, valid = "issued", "authorized", True
    else:
        current = rights.current(db, item["grant_id"])
        if current is not None and current.revoked:
            status, reason, valid = "disabled", "license_revoked", False
        else:
            status, reason, valid = "disabled", "license_changed", False
    return {
        "receipt": item["receipt"],
        "asset": item["asset"],
        "revision": item["revision"],
        "title": item["title"],
        "grant_id": item["grant_id"],
        "grant_version": item["grant_version"],
        "region": item["region"],
        "purpose": item["purpose"],
        "window": {"start": item["start"], "end": item["end"]},
        "basis": basis,
        "permission": basis,
        "status": status,
        "valid": valid,
        "reason": reason,
    }


def station_view(db, tour_row, station):
    request, hits = station_hit_map(db, station)
    view = {
        "station_id": station["station_id"],
        "position": station["position"],
        "region": station["region"],
        "purpose": station["purpose"],
        "window": {"start": station["start"], "end": station["end"]},
        "query": station["query"],
        "locale": station["locale"],
        "fallback_locale": station["fallback_locale"],
        "locale_chain": list(request.title_locales),
        "subtitle": station["subtitle"],
        "quality_floor": station["quality_floor"],
        "matched": None,
        "evidence": None,
        "authorization": None,
        "permission": None,
        "authorization_reason": None,
        "credential": None,
    }
    asset = tour_row["selected_asset"]
    revision = tour_row["selected_revision"]
    if asset is not None and revision is not None:
        if asset in hits:
            _, hit = hits[asset]
            pinned = catalog.revision_record(db, asset, revision)
            quality = pinned.quality if pinned is not None else None
            if quality is None:
                quality = hits[asset][0]["quality"]
            match = {
                "asset": asset,
                "revision": revision,
                "locale": hit.locale,
                "title": hit.title,
                "matched_terms": list(hit.match_terms),
                "score": weighted_score(quality, hit),
            }
            view["matched"] = match
            view["evidence"] = {
                "asset": asset,
                "revision": revision,
                "locale": hit.locale,
                "title": hit.title,
                "matched": list(hit.match_terms),
                "score": match["score"],
            }
        authorization, reason = coverage_for(db, asset, revision, station)
        view["authorization"] = authorization
        view["permission"] = authorization
        view["authorization_reason"] = reason

    mapping = db.execute(
        "SELECT receipt FROM tour_credential WHERE tour_id=? AND station_id=?",
        (tour_row["tour_id"], station["station_id"]),
    ).fetchone()
    if mapping is not None:
        view["credential"] = credential_status(db, mapping["receipt"])
    return view


def read_tour(db, tour_id):
    row = get_tour_row(db, tour_id)
    stations = list_stations(db, tour_id)
    snapshot = {}
    if row["plan_json"]:
        try:
            loaded = json.loads(row["plan_json"])
        except ValueError:
            loaded = {}
        if isinstance(loaded, dict):
            snapshot = loaded
    station_views = [station_view(db, row, station) for station in stations]
    confirmed = [
        item["station_id"] for item in db.execute(
            "SELECT station_id FROM tour_credential WHERE tour_id=? ORDER BY rowid",
            (row["tour_id"],),
        )
    ]
    selected = None
    if row["selected_asset"] is not None:
        pinned = catalog.revision_record(db, row["selected_asset"], row["selected_revision"])
        selected = {
            "asset": row["selected_asset"],
            "revision": row["selected_revision"],
            "tour_score": row["worst_score"],
            "quality": pinned.quality if pinned is not None else None,
        }
    return {
        "tour_id": row["tour_id"],
        "status": row["status"],
        "plan_epoch": row["plan_epoch"],
        "purpose": row["purpose"],
        "subtitle": row["subtitle"],
        "window": ({"start": row["window_start"], "end": row["window_end"]}
                   if row["window_start"] else None),
        "quality_floor": row["quality_floor"],
        "selected": selected,
        "locked": ({"station_id": row["locked_station_id"], "at": row["locked_at"]}
                   if row["locked_station_id"] else None),
        "ranking": snapshot.get("ranking", []) if isinstance(snapshot, dict) else [],
        "diagnostics": snapshot.get("diagnostics", []) if isinstance(snapshot, dict) else [],
        "stations": station_views,
        "station_count": len(stations),
        "confirmed_stations": confirmed,
        "issued_count": len(confirmed),
    }


def create_tour(db, data):
    tour_id, defaults = parse_tour_defaults(data)
    raw_stations = data.get("stations")
    if not isinstance(raw_stations, list) or not 1 <= len(raw_stations) <= MAX_STATIONS:
        raise ValueError(f"Provide 1–{MAX_STATIONS} stations")
    stations = []
    seen = set()
    for position, raw in enumerate(raw_stations, 1):
        station = parse_station(raw, position, defaults)
        if station["station_id"] in seen:
            raise ValueError(f"Duplicate station id: {station['station_id']}")
        seen.add(station["station_id"])
        stations.append(station)
    db.execute(
        """INSERT INTO tour(tour_id,status,purpose,subtitle,window_start,window_end,quality_floor)
           VALUES(?,?,?,?,?,?,?)""",
        (tour_id, "draft", defaults["purpose"], defaults["subtitle"],
         str(defaults["start"]) if defaults["start"] else None,
         str(defaults["end"]) if defaults["end"] else None,
         defaults["quality_floor"]),
    )
    db.executemany(
        """INSERT INTO tour_station(tour_id,station_id,position,region,purpose,start,end,
               query,locale,fallback_locale,subtitle,quality_floor)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(tour_id, s["station_id"], s["position"], s["region"], s["purpose"],
          s["start"], s["end"], s["query"], s["locale"], s["fallback_locale"],
          s["subtitle"], s["quality_floor"]) for s in stations],
    )
    return read_tour(db, tour_id)


def add_station(db, data):
    tour_id = catalog.text(data["tour_id"], TOUR_ID_MAX)
    row = get_tour_row(db, tour_id)
    if row["locked_station_id"] is not None:
        raise ValueError("Tour is locked after the first confirmation; station roster is fixed")
    existing = {s["station_id"] for s in list_stations(db, tour_id)}
    defaults = {
        "purpose": row["purpose"], "subtitle": row["subtitle"],
        "start": rights.day(row["window_start"]) if row["window_start"] else None,
        "end": rights.day(row["window_end"]) if row["window_end"] else None,
        "quality_floor": row["quality_floor"],
    }
    station = parse_station(data, len(existing) + 1, defaults)
    if station["station_id"] in existing:
        raise ValueError(f"Duplicate station id: {station['station_id']}")
    db.execute(
        """INSERT INTO tour_station(tour_id,station_id,position,region,purpose,start,end,
               query,locale,fallback_locale,subtitle,quality_floor)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (tour_id, station["station_id"], station["position"], station["region"],
         station["purpose"], station["start"], station["end"], station["query"],
         station["locale"], station["fallback_locale"], station["subtitle"],
         station["quality_floor"]),
    )
    return read_tour(db, tour_id)


def select_tour(db, data):
    tour_id = catalog.text(data["tour_id"], TOUR_ID_MAX)
    row = get_tour_row(db, tour_id)
    # After the first confirmation the revision is pinned forever; planning is
    # a read-only replay of the confirmed decision and never moves the pin.
    if row["locked_station_id"] is not None:
        return read_tour(db, tour_id)
    stations = list_stations(db, tour_id)
    candidates, diagnostics, _ = analyze_selection(db, stations)
    persist_plan(db, row, candidates, diagnostics)
    return read_tour(db, tour_id)


def _station_pin_evidence(db, station, asset, revision):
    """Live title hit and grant coverage for the locked revision at a station."""
    _, hits = station_hit_map(db, station)
    if asset not in hits:
        return None
    _, hit = hits[asset]
    pinned = catalog.revision_record(db, asset, revision)
    quality = pinned.quality if pinned is not None else hits[asset][0]["quality"]
    authorization, reason = coverage_for(db, asset, revision, station)
    return {
        "matched": {
            "asset": asset,
            "revision": revision,
            "locale": hit.locale,
            "title": hit.title,
            "matched_terms": list(hit.match_terms),
            "score": weighted_score(quality, hit),
        },
        "authorization": authorization,
        "authorization_reason": reason,
        "grants": rights.matching(db, asset, revision, station["region"],
                                  station["purpose"], rights.day(station["start"]),
                                  rights.day(station["end"])),
    }


def _issue_credential(db, row, station, receipt, asset, revision, title, grant, lock):
    quote = (receipt, asset, revision, grant["grant_id"], grant["version"], title,
             station["region"], station["purpose"], station["start"], station["end"])
    existing = db.execute("SELECT * FROM clearance WHERE receipt=?", (receipt,)).fetchone()
    if existing is not None and tuple(existing) != quote:
        raise ValueError("Credential receipt was issued for another search decision")
    if existing is None:
        db.execute("INSERT INTO clearance VALUES(?,?,?,?,?,?,?,?,?,?)", quote)
    db.execute(
        """INSERT INTO tour_credential(tour_id,station_id,receipt,asset,revision,
               grant_id,grant_version,title,region,purpose,start,end)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (row["tour_id"], station["station_id"], receipt, asset, revision,
         grant["grant_id"], grant["version"], title, station["region"],
         station["purpose"], station["start"], station["end"]),
    )
    if lock:
        db.execute(
            """UPDATE tour SET status='locked', locked_station_id=?,
                   locked_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
               WHERE tour_id=?""",
            (station["station_id"], row["tour_id"]),
        )
    return receipt


def _confirmation_payload(db, row, station, receipt, duplicate):
    mapping = db.execute(
        "SELECT * FROM tour_credential WHERE tour_id=? AND station_id=?",
        (row["tour_id"], station["station_id"]),
    ).fetchone()
    credential = credential_status(db, receipt)
    return {
        "tour_id": row["tour_id"],
        "station_id": station["station_id"],
        "confirmed": True,
        "issued": True,
        "duplicate": duplicate,
        "receipt": receipt,
        "asset": mapping["asset"],
        "revision": mapping["revision"],
        "title": mapping["title"],
        "authorization": credential["basis"] if credential else None,
        "permission": credential["basis"] if credential else None,
        "credential": credential,
        "tour_status": "locked" if row["locked_station_id"] else row["status"],
        "locked_station_id": row["locked_station_id"],
    }


def confirm_station(db, data):
    tour_id = catalog.text(data.get("tour_id") or (data.get("tour") or {}).get("tour_id"),
                           TOUR_ID_MAX)
    station_id = catalog.text(
        data.get("station_id") or (data.get("station") or {}).get("station_id"),
        STATION_ID_MAX,
    )
    row = get_tour_row(db, tour_id)
    stations = list_stations(db, tour_id)
    station = next((item for item in stations if item["station_id"] == station_id), None)
    if station is None:
        raise ValueError(f"Station {station_id} is not part of tour {tour_id}")

    # Natural idempotency: one credential per tour station, no duplicate issue.
    mapping = db.execute(
        "SELECT receipt FROM tour_credential WHERE tour_id=? AND station_id=?",
        (tour_id, station_id),
    ).fetchone()
    if mapping is not None:
        fresh_row = get_tour_row(db, tour_id)
        return _confirmation_payload(db, fresh_row, station, mapping["receipt"], True)

    override = data.get("receipt") or data.get("credential_id")
    receipt = catalog.text(override, RECEIPT_MAX) if override else deterministic_receipt(
        tour_id, station_id)

    if row["locked_station_id"] is None:
        # Before the first confirmation the choice is volatile: re-run the
        # whole-site selection inside this write transaction so a revocation
        # that committed first is observed and the tour is reselected.
        candidates, diagnostics, _ = analyze_selection(db, stations)
        _, choice = persist_plan(db, row, candidates, diagnostics)
        row = get_tour_row(db, tour_id)
        if choice is None:
            return {
                "tour_id": tour_id,
                "station_id": station_id,
                "confirmed": False,
                "issued": False,
                "reason": "no_common_selection",
                "tour_status": row["status"],
                "diagnostics": diagnostics,
                "tour": read_tour(db, tour_id),
            }
        evidence = next(item for item in choice["stations"]
                        if item["station_id"] == station_id)
        grant = evidence["authorization"]
        _issue_credential(db, row, station, receipt, choice["asset"],
                          choice["revision"], evidence["matched"]["title"], grant, lock=True)
        row = get_tour_row(db, tour_id)
        return _confirmation_payload(db, row, station, receipt, False)

    # After the first confirmation the revision is pinned. A station lacking
    # coverage is remediated by a same-revision supplementary grant; the
    # confirmation is retried after that permission is recorded.
    asset, revision = row["selected_asset"], row["selected_revision"]
    evidence = _station_pin_evidence(db, station, asset, revision)
    if evidence is None:
        return {
            "tour_id": tour_id,
            "station_id": station_id,
            "confirmed": False,
            "issued": False,
            "reason": "title_match_lost",
            "tour_status": row["status"],
            "tour": read_tour(db, tour_id),
        }
    if not evidence["grants"]:
        return {
            "tour_id": tour_id,
            "station_id": station_id,
            "confirmed": False,
            "issued": False,
            "reason": "missing_authorization",
            "tour_status": row["status"],
            "supplement": {
                "action": "record-permission",
                "asset": asset,
                "revision": revision,
                "grant_id": f"{tour_id}-{station_id}",
                "region": station["region"],
                "purpose": station["purpose"],
                "start": station["start"],
                "end": station["end"],
            },
            "authorization_reason": evidence["authorization_reason"],
            "tour": read_tour(db, tour_id),
        }
    grant = evidence["grants"][0].details()
    _issue_credential(db, row, station, receipt, asset, revision,
                      evidence["matched"]["title"], grant, lock=False)
    row = get_tour_row(db, tour_id)
    return _confirmation_payload(db, row, station, receipt, False)


def verify_tour_credential(db, data):
    """Check a tour credential against its pinned revision and original basis."""
    receipt = data.get("receipt")
    if receipt is None:
        tour_id = catalog.text(data["tour_id"], TOUR_ID_MAX)
        station_id = catalog.text(data["station_id"], STATION_ID_MAX)
        mapping = db.execute(
            "SELECT receipt FROM tour_credential WHERE tour_id=? AND station_id=?",
            (tour_id, station_id),
        ).fetchone()
        if mapping is None:
            return {"receipt": deterministic_receipt(tour_id, station_id),
                    "valid": False, "reason": "unknown_receipt"}
        receipt = mapping["receipt"]
    receipt = catalog.text(receipt, RECEIPT_MAX)
    credential = db.execute("SELECT * FROM tour_credential WHERE receipt=?", (receipt,)).fetchone()
    if credential is None:
        return {"receipt": receipt, "valid": False, "reason": "unknown_receipt"}
    on = rights.day(data["on"]) if data.get("on") else None
    if on is not None and not (rights.day(credential["start"]) <= on
                               < rights.day(credential["end"])):
        return {"receipt": receipt, "valid": False, "reason": "outside_delivery_window"}
    grants = rights.matching(db, credential["asset"], credential["revision"],
                             credential["region"], credential["purpose"],
                             rights.day(credential["start"]), rights.day(credential["end"]))
    match = next((grant for grant in grants
                  if (grant.grant_id, grant.version)
                  == (credential["grant_id"], credential["grant_version"])), None)
    if match is None:
        current = rights.current(db, credential["grant_id"])
        reason = ("license_revoked" if current is not None and current.revoked
                  else "license_changed")
        return {"receipt": receipt, "valid": False, "reason": reason,
                "revision": credential["revision"]}
    pinned = catalog.revision_record(db, credential["asset"], credential["revision"])
    return {
        "receipt": receipt,
        "valid": True,
        "reason": "authorized",
        "asset": credential["asset"],
        "revision": credential["revision"],
        "script": pinned.script if pinned else None,
        "checksum": pinned.checksum if pinned else None,
        "permission": match.details(),
    }


def list_tours(db, data=None):
    rows = db.execute(
        """SELECT t.tour_id,t.status,t.plan_epoch,t.selected_asset,t.selected_revision,
                  t.locked_station_id,
                  (SELECT count(*) FROM tour_station s WHERE s.tour_id=t.tour_id) AS stations,
                  (SELECT count(*) FROM tour_credential c WHERE c.tour_id=t.tour_id) AS credentials
           FROM tour t ORDER BY t.rowid"""
    ).fetchall()
    return {"tours": [dict(row) for row in rows]}
