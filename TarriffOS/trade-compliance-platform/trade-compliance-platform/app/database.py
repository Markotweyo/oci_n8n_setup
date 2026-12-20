"""SQLite schema (with FTS5) and repository layer.

Every query lives behind a repository method so the storage engine can be swapped for
PostgreSQL later without touching the engines:

* ``hts_nodes.parent_code`` / ``full_path``  -> ``ltree`` column (path = chapter.heading.subheading...)
* ``hts_fts`` / ``rulings_fts`` / ``eccn_fts`` -> ``tsvector`` GIN indexes, or ``pgvector`` embeddings
* ``usage_monthly`` reservation               -> ``UPDATE ... WHERE used + :n <= :quota RETURNING``

All repositories are synchronous and thread-safe (one connection per call); async callers use
``asyncio.to_thread``.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

# --------------------------------------------------------------------------- helpers
SECTION_RANGES = [
    ("I", 1, 5), ("II", 6, 14), ("III", 15, 15), ("IV", 16, 24), ("V", 25, 27), ("VI", 28, 38),
    ("VII", 39, 40), ("VIII", 41, 43), ("IX", 44, 46), ("X", 47, 49), ("XI", 50, 63), ("XII", 64, 67),
    ("XIII", 68, 70), ("XIV", 71, 71), ("XV", 72, 83), ("XVI", 84, 85), ("XVII", 86, 89),
    ("XVIII", 90, 92), ("XIX", 93, 93), ("XX", 94, 96), ("XXI", 97, 97), ("XXII", 98, 99),
]

_STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "for", "to", "in", "on", "with", "without", "by", "is", "are",
    "be", "as", "at", "from", "this", "that", "it", "its", "not", "other", "than", "such", "into",
}


def section_for_chapter(chapter: int) -> Optional[str]:
    for name, lo, hi in SECTION_RANGES:
        if lo <= chapter <= hi:
            return name
    return None


def normalize_code(value: Optional[str]) -> str:
    return re.sub(r"\D", "", value or "")


def format_hts(digits: str) -> str:
    d = normalize_code(digits)
    parts = [d[:4], d[4:6], d[6:8], d[8:10]]
    return ".".join(p for p in parts if p)


def fts_query(text: str, operator: str = "OR", prefix: bool = True, max_terms: int = 24) -> str:
    """Build a safe FTS5 MATCH expression from free text (tokens only, never raw syntax)."""
    seen: List[str] = []
    for tok in re.findall(r"[A-Za-z0-9]+", (text or "").lower()):
        if len(tok) < 2 or tok in _STOPWORDS or tok in seen:
            continue
        seen.append(tok)
        if len(seen) >= max_terms:
            break
    if not seen:
        return ""
    terms = [f'"{t}"*' if prefix and len(t) >= 3 else f'"{t}"' for t in seen]
    return f" {operator} ".join(terms)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(r: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(r) if r is not None else None


def _rows(rs: Iterable[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(r) for r in rs]


# --------------------------------------------------------------------------- schema
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS hts_nodes (
    code TEXT PRIMARY KEY,
    htsno TEXT NOT NULL,
    description TEXT NOT NULL,
    full_path TEXT NOT NULL,
    indent_level INTEGER NOT NULL,
    parent_code TEXT,
    is_leaf INTEGER NOT NULL DEFAULT 0,
    is_group INTEGER NOT NULL DEFAULT 0,
    chapter TEXT,
    heading TEXT,
    sort_order INTEGER NOT NULL,
    units TEXT,
    general_rate TEXT,
    special_rate TEXT,
    other_rate TEXT,
    general_parsed TEXT,
    special_parsed TEXT,
    other_parsed TEXT,
    footnotes TEXT
);
CREATE INDEX IF NOT EXISTS idx_hts_parent ON hts_nodes(parent_code, sort_order);
CREATE INDEX IF NOT EXISTS idx_hts_heading ON hts_nodes(heading, sort_order);
CREATE INDEX IF NOT EXISTS idx_hts_chapter ON hts_nodes(chapter);
CREATE INDEX IF NOT EXISTS idx_hts_leaf ON hts_nodes(is_leaf, is_group);
CREATE VIRTUAL TABLE IF NOT EXISTS hts_fts USING fts5(
    code UNINDEXED, description, full_path, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS legal_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,              -- section | chapter
    ref TEXT NOT NULL,                -- 'XI' or '61'
    note_number TEXT NOT NULL,
    note_ref TEXT NOT NULL UNIQUE,    -- 'Chapter 61 Note 2'
    text TEXT NOT NULL,
    is_exclusion INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_notes_scope ON legal_notes(scope, ref);

CREATE TABLE IF NOT EXISTS ch99_measures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    measure_type TEXT NOT NULL,       -- SECTION_301 | SECTION_232 | RECIPROCAL | IEEPA_OTHER | OTHER
    ch99_code TEXT NOT NULL,
    description TEXT NOT NULL,
    hts_prefix TEXT NOT NULL,         -- digits only
    origin_countries TEXT NOT NULL,   -- 'CN,HK' or '*'
    exclude_origins TEXT NOT NULL DEFAULT '',
    destination_country TEXT NOT NULL DEFAULT 'US',
    ad_valorem_pct REAL NOT NULL DEFAULT 0,
    specific_amount REAL,
    specific_unit TEXT,
    effective_date TEXT,
    expiry_date TEXT,
    blocks_de_minimis INTEGER NOT NULL DEFAULT 0,
    supersedes TEXT NOT NULL DEFAULT '',   -- comma list of measure types displaced when this applies
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_ch99_prefix ON ch99_measures(hts_prefix);

CREATE TABLE IF NOT EXISTS rulings (
    ruling_number TEXT PRIMARY KEY,
    hts_code TEXT,
    hts_codes_raw TEXT,
    title TEXT,
    summary TEXT,
    ruling_date TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS rulings_fts USING fts5(
    ruling_number UNINDEXED, hts_code UNINDEXED, title, summary, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS eccn (
    eccn TEXT PRIMARY KEY,
    category TEXT,
    product_group TEXT,
    description TEXT NOT NULL,
    control_reasons TEXT,
    license_exceptions TEXT,
    technical_parameters TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS eccn_fts USING fts5(
    eccn UNINDEXED, description, technical_parameters, control_reasons, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS csl_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    csl_id TEXT,
    source TEXT,
    entity_number TEXT,
    entity_type TEXT,
    name TEXT NOT NULL,
    alt_names TEXT,
    addresses TEXT,
    programs TEXT,
    source_list_url TEXT
);
CREATE INDEX IF NOT EXISTS idx_csl_name ON csl_entities(name);
CREATE VIRTUAL TABLE IF NOT EXISTS csl_fts USING fts5(
    name, alt_names, source, programs, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash TEXT NOT NULL UNIQUE,
    key_prefix TEXT NOT NULL,
    owner TEXT NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN ('free','pro','enterprise')),
    monthly_quota INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_monthly (
    key_id INTEGER NOT NULL,
    month TEXT NOT NULL,
    requests_used INTEGER NOT NULL DEFAULT 0,
    cache_hits INTEGER NOT NULL DEFAULT 0,
    tokens_saved INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key_id, month)
);

CREATE TABLE IF NOT EXISTS response_cache (
    cache_key TEXT PRIMARY KEY,
    endpoint TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS watchlist (
    key_id INTEGER NOT NULL,
    sku TEXT NOT NULL,
    product_description TEXT NOT NULL,
    hts_code TEXT NOT NULL,
    origin_country TEXT,
    destination_country TEXT NOT NULL,
    confidence REAL,
    status TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    PRIMARY KEY (key_id, sku)
);

CREATE TABLE IF NOT EXISTS webhook_subscriptions (
    id TEXT PRIMARY KEY,
    key_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    events_json TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_webhooks_key ON webhook_subscriptions(key_id, created_at);
"""


class QuotaExceeded(Exception):
    def __init__(self, used: int, quota: int, requested: int):
        super().__init__(f"Monthly quota exceeded: {used}/{quota} used, {requested} requested")
        self.used, self.quota, self.requested = used, quota, requested


class Database:
    def __init__(self, path: str):
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def session(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        except BaseException:
            if write:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        conn = self._connect()
        try:
            try:
                conn.executescript(SCHEMA)
            except sqlite3.OperationalError as exc:
                if "fts5" in str(exc).lower():
                    raise RuntimeError("This SQLite build lacks FTS5 support; install a build with FTS5.") from exc
                raise
        finally:
            conn.close()


# --------------------------------------------------------------------------- repositories
class MetaRepository:
    def __init__(self, db: Database):
        self.db = db

    def get(self, key: str) -> Optional[str]:
        with self.db.session() as c:
            r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return r["value"] if r else None

    def set(self, key: str, value: str) -> None:
        with self.db.session(write=True) as c:
            c.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, value))

    def counts(self) -> Dict[str, int]:
        with self.db.session() as c:
            return {
                t: c.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
                for t in ("hts_nodes", "legal_notes", "ch99_measures", "rulings", "eccn", "csl_entities")
            }


class HtsRepository:
    def __init__(self, db: Database):
        self.db = db

    # ---- writes
    def replace_all(self, nodes: Sequence[Dict[str, Any]]) -> None:
        with self.db.session(write=True) as c:
            c.execute("DELETE FROM hts_nodes")
            c.execute("DELETE FROM hts_fts")
            c.executemany(
                """INSERT OR REPLACE INTO hts_nodes(code,htsno,description,full_path,indent_level,parent_code,
                   is_leaf,is_group,chapter,heading,sort_order,units,general_rate,special_rate,other_rate,
                   general_parsed,special_parsed,other_parsed,footnotes)
                   VALUES(:code,:htsno,:description,:full_path,:indent_level,:parent_code,:is_leaf,:is_group,
                   :chapter,:heading,:sort_order,:units,:general_rate,:special_rate,:other_rate,
                   :general_parsed,:special_parsed,:other_parsed,:footnotes)""",
                nodes,
            )
            c.executemany(
                "INSERT INTO hts_fts(code,description,full_path) VALUES(?,?,?)",
                [(n["code"], n["description"], n["full_path"]) for n in nodes if not n["is_group"]],
            )

    # ---- reads
    def get(self, code: str) -> Optional[Dict[str, Any]]:
        with self.db.session() as c:
            return _row(c.execute("SELECT * FROM hts_nodes WHERE code=?", (normalize_code(code) or code,)).fetchone())

    def exists_leaf(self, code: str) -> Optional[Dict[str, Any]]:
        with self.db.session() as c:
            return _row(c.execute(
                "SELECT * FROM hts_nodes WHERE code=? AND is_leaf=1 AND is_group=0", (normalize_code(code),)
            ).fetchone())

    def lineage(self, code: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        cur = self.get(code)
        guard = 0
        while cur and cur.get("parent_code") and guard < 20:
            cur = self.get(cur["parent_code"])
            if cur:
                out.append(cur)
            guard += 1
        return list(reversed(out))

    def children(self, code: str) -> List[Dict[str, Any]]:
        with self.db.session() as c:
            rows = _rows(c.execute("SELECT * FROM hts_nodes WHERE parent_code=? ORDER BY sort_order", (code,)))
            if not rows and len(code) == 4 and c.execute("SELECT 1 FROM hts_nodes WHERE code=?", (code,)).fetchone() is None:
                rows = _rows(c.execute(
                    "SELECT * FROM hts_nodes WHERE heading=? AND parent_code IS NULL ORDER BY sort_order", (code,)))
            return rows

    def subtree(self, heading: str) -> List[Dict[str, Any]]:
        with self.db.session() as c:
            return _rows(c.execute("SELECT * FROM hts_nodes WHERE heading=? ORDER BY sort_order", (heading,)))

    def resolve_rates(self, code: str) -> Optional[Dict[str, Any]]:
        """Return the node with duty rates inherited from the nearest ancestor that carries a rate."""
        node = self.get(code)
        if not node:
            return None
        cur: Optional[Dict[str, Any]] = node
        guard = 0
        while cur and not (cur.get("general_rate") or "").strip() and cur.get("parent_code") and guard < 20:
            cur = self.get(cur["parent_code"])
            guard += 1
        src = cur if cur and (cur.get("general_rate") or "").strip() else node
        merged = dict(node)
        for k in ("general_rate", "special_rate", "other_rate", "general_parsed", "special_parsed", "other_parsed", "units"):
            merged[k] = src.get(k) if (src.get("general_rate") or "").strip() else node.get(k)
        merged["rate_source_code"] = src["code"] if (src.get("general_rate") or "").strip() else None
        return merged

    def search(self, q: str, limit: int = 20, offset: int = 0, chapter: Optional[str] = None,
               leaf_only: bool = False) -> List[Dict[str, Any]]:
        digits = normalize_code(q)
        with self.db.session() as c:
            if digits and re.fullmatch(r"[\d.\s]+", q.strip()):
                sql = "SELECT n.*, 0.0 AS score FROM hts_nodes n WHERE n.code LIKE ? AND n.is_group=0"
                params: List[Any] = [digits + "%"]
                if chapter:
                    sql += " AND n.chapter=?"; params.append(chapter)
                if leaf_only:
                    sql += " AND n.is_leaf=1"
                sql += " ORDER BY n.sort_order LIMIT ? OFFSET ?"
                params += [limit, offset]
                return _rows(c.execute(sql, params))

            def run(expr: str, lim: int, off: int) -> List[Dict[str, Any]]:
                if not expr:
                    return []
                sql = """SELECT n.*, f.score FROM
                         (SELECT code, bm25(hts_fts, 0.0, 5.0, 1.0) AS score FROM hts_fts
                          WHERE hts_fts MATCH ? ORDER BY score LIMIT 800) f
                         JOIN hts_nodes n ON n.code = f.code WHERE 1=1"""
                params: List[Any] = [expr]
                if chapter:
                    sql += " AND n.chapter=?"; params.append(chapter)
                if leaf_only:
                    sql += " AND n.is_leaf=1"
                sql += " ORDER BY f.score LIMIT ? OFFSET ?"
                params += [lim, off]
                return _rows(c.execute(sql, params))

            results = run(fts_query(q, "AND"), limit, offset)
            if len(results) < limit and offset == 0:
                seen = {r["code"] for r in results}
                for r in run(fts_query(q, "OR"), limit * 2, 0):
                    if r["code"] not in seen:
                        results.append(r)
                        seen.add(r["code"])
                    if len(results) >= limit:
                        break
            return results[:limit]

    def candidate_headings(self, text: str, limit: int = 12) -> List[Dict[str, Any]]:
        expr = fts_query(text, "OR")
        if not expr:
            return []
        with self.db.session() as c:
            rows = _rows(c.execute(
                """SELECT n.heading AS heading, MIN(f.score) AS best, COUNT(*) AS hits
                   FROM (SELECT code, bm25(hts_fts, 0.0, 5.0, 1.0) AS score FROM hts_fts
                         WHERE hts_fts MATCH ? ORDER BY score LIMIT 600) f
                   JOIN hts_nodes n ON n.code = f.code
                   WHERE n.heading IS NOT NULL AND n.chapter NOT IN ('98','99')
                   GROUP BY n.heading ORDER BY best ASC, hits DESC LIMIT ?""", (expr, limit)))
            out = []
            for r in rows:
                h = self.get_in(c, r["heading"])
                out.append({
                    "heading": r["heading"],
                    "description": h["description"] if h else "(heading row not present in dataset)",
                    "chapter": r["heading"][:2],
                    "score": r["best"],
                })
            return out

    @staticmethod
    def get_in(conn: sqlite3.Connection, code: str) -> Optional[Dict[str, Any]]:
        return _row(conn.execute("SELECT * FROM hts_nodes WHERE code=?", (code,)).fetchone())

    def sample_children(self, heading: str, text: str, n: int = 6) -> List[Dict[str, Any]]:
        expr = fts_query(text, "OR")
        with self.db.session() as c:
            if expr:
                rows = _rows(c.execute(
                    """SELECT n.* FROM (SELECT code, bm25(hts_fts, 0.0, 5.0, 1.0) AS s FROM hts_fts
                       WHERE hts_fts MATCH ? ORDER BY s LIMIT 600) f JOIN hts_nodes n ON n.code=f.code
                       WHERE n.heading=? AND n.code<>? ORDER BY f.s LIMIT ?""", (expr, heading, heading, n)))
                if rows:
                    return rows
            return _rows(c.execute(
                "SELECT * FROM hts_nodes WHERE heading=? AND code<>? AND is_group=0 ORDER BY sort_order LIMIT ?",
                (heading, heading, n)))


class NotesRepository:
    def __init__(self, db: Database):
        self.db = db

    def replace_all(self, notes: Sequence[Dict[str, Any]]) -> None:
        with self.db.session(write=True) as c:
            c.execute("DELETE FROM legal_notes")
            c.executemany(
                """INSERT OR REPLACE INTO legal_notes(scope,ref,note_number,note_ref,text,is_exclusion)
                   VALUES(:scope,:ref,:note_number,:note_ref,:text,:is_exclusion)""", notes)

    def for_scopes(self, chapters: Sequence[str], sections: Sequence[str]) -> List[Dict[str, Any]]:
        with self.db.session() as c:
            out: List[Dict[str, Any]] = []
            for ch in chapters:
                out += _rows(c.execute("SELECT * FROM legal_notes WHERE scope='chapter' AND ref=? ORDER BY id", (str(int(ch)),)))
            for sec in sections:
                out += _rows(c.execute("SELECT * FROM legal_notes WHERE scope='section' AND ref=? ORDER BY id", (sec,)))
            return out


class Ch99Repository:
    def __init__(self, db: Database):
        self.db = db

    def replace_all(self, measures: Sequence[Dict[str, Any]]) -> None:
        with self.db.session(write=True) as c:
            c.execute("DELETE FROM ch99_measures")
            c.executemany(
                """INSERT INTO ch99_measures(measure_type,ch99_code,description,hts_prefix,origin_countries,
                   exclude_origins,destination_country,ad_valorem_pct,specific_amount,specific_unit,effective_date,
                   expiry_date,blocks_de_minimis,supersedes,notes)
                   VALUES(:measure_type,:ch99_code,:description,:hts_prefix,:origin_countries,:exclude_origins,
                   :destination_country,:ad_valorem_pct,:specific_amount,:specific_unit,:effective_date,
                   :expiry_date,:blocks_de_minimis,:supersedes,:notes)""", measures)

    def count(self) -> int:
        with self.db.session() as c:
            return int(c.execute("SELECT COUNT(*) AS n FROM ch99_measures").fetchone()["n"])

    def applicable(self, hts_digits: str, origin: Optional[str], destination: str,
                   on: Optional[date] = None) -> List[Dict[str, Any]]:
        on_s = (on or date.today()).isoformat()
        with self.db.session() as c:
            rows = _rows(c.execute(
                """SELECT * FROM ch99_measures WHERE ? LIKE hts_prefix || '%'
                   AND destination_country IN (?, '*')
                   AND (effective_date IS NULL OR effective_date <= ?)
                   AND (expiry_date IS NULL OR expiry_date >= ?)
                   ORDER BY measure_type, ch99_code""", (hts_digits, destination.upper(), on_s, on_s)))
        out = []
        for r in rows:
            origins = {o.strip().upper() for o in r["origin_countries"].split(",") if o.strip()}
            excluded = {o.strip().upper() for o in (r["exclude_origins"] or "").split(",") if o.strip()}
            if origin is not None:
                o = origin.upper()
                if o in excluded or ("*" not in origins and o not in origins):
                    continue
            out.append(r)
        return out


class RulingsRepository:
    def __init__(self, db: Database):
        self.db = db

    def replace_all(self, rulings: Sequence[Dict[str, Any]]) -> None:
        with self.db.session(write=True) as c:
            c.execute("DELETE FROM rulings")
            c.execute("DELETE FROM rulings_fts")
            c.executemany(
                """INSERT OR REPLACE INTO rulings(ruling_number,hts_code,hts_codes_raw,title,summary,ruling_date)
                   VALUES(:ruling_number,:hts_code,:hts_codes_raw,:title,:summary,:ruling_date)""", rulings)
            c.executemany("INSERT INTO rulings_fts(ruling_number,hts_code,title,summary) VALUES(?,?,?,?)",
                          [(r["ruling_number"], r["hts_code"], r["title"], r["summary"]) for r in rulings])

    def search(self, text: str, limit: int = 5) -> List[Dict[str, Any]]:
        expr = fts_query(text, "OR")
        if not expr:
            return []
        with self.db.session() as c:
            return _rows(c.execute(
                """SELECT r.* FROM (SELECT ruling_number, bm25(rulings_fts, 0.0, 0.0, 3.0, 1.0) AS s FROM rulings_fts
                   WHERE rulings_fts MATCH ? ORDER BY s LIMIT ?) f
                   JOIN rulings r ON r.ruling_number=f.ruling_number ORDER BY f.s""", (expr, limit)))


class EccnRepository:
    def __init__(self, db: Database):
        self.db = db

    def replace_all(self, entries: Sequence[Dict[str, Any]]) -> None:
        with self.db.session(write=True) as c:
            c.execute("DELETE FROM eccn")
            c.execute("DELETE FROM eccn_fts")
            c.executemany(
                """INSERT OR REPLACE INTO eccn(eccn,category,product_group,description,control_reasons,
                   license_exceptions,technical_parameters)
                   VALUES(:eccn,:category,:product_group,:description,:control_reasons,:license_exceptions,
                   :technical_parameters)""", entries)
            c.executemany("INSERT INTO eccn_fts(eccn,description,technical_parameters,control_reasons) VALUES(?,?,?,?)",
                          [(e["eccn"], e["description"], e["technical_parameters"] or "", e["control_reasons"] or "")
                           for e in entries])

    def get(self, eccn: str) -> Optional[Dict[str, Any]]:
        with self.db.session() as c:
            return _row(c.execute("SELECT * FROM eccn WHERE eccn=?", (eccn.upper(),)).fetchone())

    def search(self, text: str, limit: int = 8) -> List[Dict[str, Any]]:
        expr = fts_query(text, "OR")
        if not expr:
            return []
        with self.db.session() as c:
            return _rows(c.execute(
                """SELECT e.* FROM (SELECT eccn, bm25(eccn_fts, 0.0, 3.0, 2.0, 0.5) AS s FROM eccn_fts
                   WHERE eccn_fts MATCH ? ORDER BY s LIMIT ?) f JOIN eccn e ON e.eccn=f.eccn ORDER BY f.s""",
                (expr, limit)))


class CslRepository:
    def __init__(self, db: Database):
        self.db = db

    def replace_all(self, entities: Sequence[Dict[str, Any]]) -> None:
        with self.db.session(write=True) as c:
            c.execute("DELETE FROM csl_entities")
            c.execute("DELETE FROM csl_fts")
            c.executemany(
                """INSERT INTO csl_entities(csl_id,source,entity_number,entity_type,name,alt_names,
                   addresses,programs,source_list_url)
                   VALUES(:csl_id,:source,:entity_number,:entity_type,:name,:alt_names,
                   :addresses,:programs,:source_list_url)""",
                entities,
            )
            c.execute(
                """INSERT INTO csl_fts(rowid,name,alt_names,source,programs)
                   SELECT id,name,alt_names,source,programs FROM csl_entities"""
            )

    def search(self, text: str, limit: int = 20) -> List[Dict[str, Any]]:
        expr = fts_query(text, "AND")
        if not expr:
            return []
        with self.db.session() as c:
            return _rows(c.execute(
                """SELECT e.* FROM (
                       SELECT rowid, bm25(csl_fts, 5.0, 2.0, 0.5, 0.5) AS s
                       FROM csl_fts WHERE csl_fts MATCH ? ORDER BY s LIMIT ?
                   ) f JOIN csl_entities e ON e.id=f.rowid ORDER BY f.s""",
                (expr, limit),
            ))


class KeyRepository:
    def __init__(self, db: Database):
        self.db = db

    def create(self, key_hash: str, prefix: str, owner: str, tier: str, monthly_quota: Optional[int]) -> int:
        with self.db.session(write=True) as c:
            cur = c.execute(
                "INSERT INTO api_keys(key_hash,key_prefix,owner,tier,monthly_quota,active,created_at) VALUES(?,?,?,?,?,1,?)",
                (key_hash, prefix, owner, tier, monthly_quota, _now()))
            return int(cur.lastrowid)

    def by_hash(self, key_hash: str) -> Optional[Dict[str, Any]]:
        with self.db.session() as c:
            return _row(c.execute("SELECT * FROM api_keys WHERE key_hash=? AND active=1", (key_hash,)).fetchone())


class UsageRepository:
    def __init__(self, db: Database):
        self.db = db

    def reserve(self, key_id: int, month: str, units: int, quota: int) -> int:
        """Atomically reserve units; raises QuotaExceeded. Returns the new consumed count."""
        with self.db.session(write=True) as c:
            c.execute("INSERT OR IGNORE INTO usage_monthly(key_id,month) VALUES(?,?)", (key_id, month))
            used = c.execute("SELECT requests_used FROM usage_monthly WHERE key_id=? AND month=?",
                             (key_id, month)).fetchone()["requests_used"]
            if used + units > quota:
                raise QuotaExceeded(used, quota, units)
            c.execute("UPDATE usage_monthly SET requests_used=requests_used+? WHERE key_id=? AND month=?",
                      (units, key_id, month))
            return used + units

    def refund(self, key_id: int, month: str, units: int) -> None:
        if units <= 0:
            return
        with self.db.session(write=True) as c:
            c.execute("UPDATE usage_monthly SET requests_used=MAX(0, requests_used-?) WHERE key_id=? AND month=?",
                      (units, key_id, month))

    def record_cache_hits(self, key_id: int, month: str, hits: int, tokens_saved: int) -> None:
        with self.db.session(write=True) as c:
            c.execute("INSERT OR IGNORE INTO usage_monthly(key_id,month) VALUES(?,?)", (key_id, month))
            c.execute("UPDATE usage_monthly SET cache_hits=cache_hits+?, tokens_saved=tokens_saved+? "
                      "WHERE key_id=? AND month=?", (hits, tokens_saved, key_id, month))

    def get(self, key_id: int, month: str) -> Dict[str, Any]:
        with self.db.session() as c:
            r = c.execute("SELECT * FROM usage_monthly WHERE key_id=? AND month=?", (key_id, month)).fetchone()
            return dict(r) if r else {"key_id": key_id, "month": month, "requests_used": 0, "cache_hits": 0, "tokens_saved": 0}


class CacheRepository:
    def __init__(self, db: Database):
        self.db = db

    def get(self, key: str) -> Optional[str]:
        with self.db.session(write=True) as c:
            r = c.execute("SELECT response_json FROM response_cache WHERE cache_key=?", (key,)).fetchone()
            if not r:
                return None
            c.execute("UPDATE response_cache SET hit_count=hit_count+1 WHERE cache_key=?", (key,))
            return r["response_json"]

    def put(self, key: str, endpoint: str, response_json: str) -> None:
        with self.db.session(write=True) as c:
            c.execute(
                """INSERT INTO response_cache(cache_key,endpoint,response_json,created_at) VALUES(?,?,?,?)
                   ON CONFLICT(cache_key) DO UPDATE SET response_json=excluded.response_json""",
                (key, endpoint, response_json, _now()))


class WatchlistRepository:
    def __init__(self, db: Database):
        self.db = db

    def list_for_key(self, key_id: int) -> List[Dict[str, Any]]:
        with self.db.session() as c:
            return _rows(c.execute(
                "SELECT sku,product_description,hts_code,origin_country,destination_country,confidence,status,saved_at "
                "FROM watchlist WHERE key_id=? ORDER BY saved_at DESC", (key_id,)))

    def save(self, key_id: int, entry: Dict[str, Any]) -> Dict[str, Any]:
        saved_at = _now()
        with self.db.session(write=True) as c:
            c.execute(
                """INSERT INTO watchlist(key_id,sku,product_description,hts_code,origin_country,
                   destination_country,confidence,status,saved_at) VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(key_id,sku) DO UPDATE SET product_description=excluded.product_description,
                   hts_code=excluded.hts_code,origin_country=excluded.origin_country,
                   destination_country=excluded.destination_country,confidence=excluded.confidence,
                   status=excluded.status,saved_at=excluded.saved_at""",
                (key_id, entry["sku"], entry["product_description"], entry["hts_code"],
                 entry.get("origin_country"), entry["destination_country"], entry.get("confidence"),
                 entry["status"], saved_at))
        return {**entry, "saved_at": saved_at}

    def delete(self, key_id: int, sku: str) -> bool:
        with self.db.session(write=True) as c:
            cur = c.execute("DELETE FROM watchlist WHERE key_id=? AND sku=?", (key_id, sku))
            return cur.rowcount > 0


class WebhookRepository:
    def __init__(self, db: Database):
        self.db = db

    def list_for_key(self, key_id: int) -> List[Dict[str, Any]]:
        with self.db.session() as c:
            rows = _rows(c.execute(
                "SELECT id,url,events_json,active,created_at FROM webhook_subscriptions "
                "WHERE key_id=? ORDER BY created_at DESC", (key_id,)))
        return [{**row, "events": json.loads(row.pop("events_json")), "active": bool(row["active"])} for row in rows]

    def create(self, key_id: int, subscription_id: str, url: str, events: Sequence[str]) -> Dict[str, Any]:
        created_at = _now()
        events_json = json.dumps(list(dict.fromkeys(events)))
        with self.db.session(write=True) as c:
            c.execute(
                "INSERT INTO webhook_subscriptions(id,key_id,url,events_json,active,created_at) VALUES(?,?,?,?,1,?)",
                (subscription_id, key_id, url, events_json, created_at))
        return {"id": subscription_id, "url": url, "events": json.loads(events_json),
                "active": True, "created_at": created_at}


@dataclass
class Repos:
    db: Database
    meta: MetaRepository
    hts: HtsRepository
    notes: NotesRepository
    ch99: Ch99Repository
    rulings: RulingsRepository
    eccn: EccnRepository
    csl: CslRepository
    keys: KeyRepository
    usage: UsageRepository
    cache: CacheRepository
    watchlist: WatchlistRepository
    webhooks: WebhookRepository

    @classmethod
    def create(cls, db: Database) -> "Repos":
        return cls(db, MetaRepository(db), HtsRepository(db), NotesRepository(db), Ch99Repository(db),
                   RulingsRepository(db), EccnRepository(db), CslRepository(db), KeyRepository(db),
                   UsageRepository(db), CacheRepository(db), WatchlistRepository(db), WebhookRepository(db))


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
