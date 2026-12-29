"""Local search over everything the machine knows, so Claude searches instead of reading folders.

SQLite full-text search (FTS5, BM25 ranking) is built into Python: no API, no model download,
no server. Each file is split into small pieces (see chunking.py); a search returns the few
pieces that match, with the exact lines to read. The index updates itself before every search
and only re-reads files that changed, so it stays fast with thousands of files.

Every result carries its collection and whose it is, so the ownership firewall holds: voice
examples only ever come from the owner's own collections (`--voice`).
"""

import hashlib
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from src.core.config import Settings
from src.core.files import iter_files
from src.core.schemas import Ownership, SourceType, policy_for
from src.ingestion.readers import TEXT_EXTENSIONS, ReadError, is_readable, readable_text
from src.retrieval.chunking import Document, chunk_markdown, chunk_plain, title_from_name

SCHEMA_VERSION = "2"  # bump when chunking or the tables change: the index then rebuilds itself
DB_NAME = "search.db"
MARKDOWN = frozenset({".md", ".markdown"})
PER_FILE = 3  # at most this many results from one file, so one long file can't crowd out the rest
# Files at a collection's top level that aren't searched: rules, generated lists and logs.
NOT_INDEXED = {"knowledge": frozenset({"index.md", "catalog.md"}), "library": frozenset({"changelog.md"})}

# Words too common to search for. Kept short on purpose: "how", "why" and "best" stay out,
# but words like "flow" or "email" stay in (BM25 already weighs common words down).
STOPWORDS = frozenset(
    """a about above after again all also am an and any are as at be because been before being
    below between both but by can could did do does doing down during each few for from further
    had has have having he her here hers him his how i if in into is it its itself just me more
    most my no nor not now of off on once only or other our ours out over own same she should so
    some such than that the their theirs them then there these they this those through to too
    under until up very was we were what when where which while who whom why will with would you
    your yours yourself""".split()
)
_WORD = re.compile(r"\w+")
_PHRASE = re.compile(r'"([^"]*)"?')


class UnknownCollection(ValueError):
    """--in named something that isn't a collection or a group."""


# --------------------------------------------------------------------------- collections


@dataclass(frozen=True)
class Collection:
    name: str  # knowledge, library, or a source name from config.yaml (my_posts, competitors...)
    root: Path
    group: str  # knowledge | library | brain | research | content
    label: str  # how results are labelled: facts, X patterns, your voice, not yours...
    voice: bool  # may be used as an example of the owner's voice
    default: bool  # searched when --in isn't given
    recursive: bool = True
    raw_originals: bool = False  # PDFs and other originals here are raw; their .md notes are the summary


GROUPS = ("knowledge", "library", "brain", "research", "content")


def collections(settings: Settings) -> list[Collection]:
    """What gets searched, in order. Identity files are read directly, never searched."""
    found = [
        Collection("knowledge", settings.paths.knowledge, "knowledge", "facts", False, True),
        Collection("library", settings.paths.library, "library", "X patterns", False, True),
    ]
    for source in settings.sources:
        policy = policy_for(source.source_type)
        if policy.ownership is Ownership.EXTERNAL:
            group, label = "research", "not yours"
        elif source.source_type is SourceType.GENERATED:
            group, label = "content", "AI-assisted"
        elif source.source_type is SourceType.CONTENT_IDEA:
            group, label = "content", "yours"
        else:
            group, label = "brain", "your voice" if policy.voice_eligible else "yours"
        found.append(
            Collection(
                name=source.name,
                root=source.path,
                group=group,
                label=label,
                voice=policy.voice_eligible,
                default=source.source_type is not SourceType.GENERATED,
                recursive=source.recursive,
                raw_originals=source.source_type is SourceType.RESOURCE,
            )
        )
    return found


@dataclass(frozen=True)
class Scope:
    """What a search covers: whole collections, plus topic folders (`--in mogul`)."""

    whole: list[Collection]
    topics: tuple[str, ...] = ()
    folders: tuple[str, ...] = ()  # the topics' folders, project-relative, each ending in "/"


def topic_folders(settings: Settings) -> dict[str, list[str]]:
    """The topics --in accepts: every folder of the knowledge base and of research/resources, by
    name. A topic covers both, so `--in mogul` means knowledge/mogul/ and research/resources/mogul/."""
    roots = [settings.paths.knowledge]
    roots += [source.path for source in settings.sources if source.source_type is SourceType.RESOURCE]
    found: dict[str, list[str]] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for folder in sorted(root.iterdir()):
            if folder.is_dir() and not folder.name.startswith(("_", ".")):
                found.setdefault(folder.name.lower(), []).append(settings.relative(folder) + "/")
    return found


def resolve_scope(settings: Settings, within: Iterable[str] = (), voice_only: bool = False) -> Scope:
    """What a search covers: the defaults, or what --in names (a collection, a group or a topic)."""
    every = collections(settings)
    wanted = [item.strip().lower() for item in within if item.strip()]
    if not wanted:
        chosen = [c for c in every if c.default or (voice_only and c.voice)]
        return Scope([c for c in chosen if c.voice] if voice_only else chosen)
    names: set[str] = set()
    topics: list[str] = []
    folders: list[str] = []
    known_topics: dict[str, list[str]] | None = None
    for key in wanted:
        matched = [c.name for c in every if key in (c.name, c.group)]
        if matched:
            names.update(matched)
            continue
        if known_topics is None:
            known_topics = topic_folders(settings)
        if key not in known_topics:
            choices = sorted({c.group for c in every} | {c.name for c in every})
            raise UnknownCollection(
                f"no collection, group or topic called {key!r}; choose from: {', '.join(choices)}; "
                f"or a topic: {', '.join(sorted(known_topics))}"
            )
        if key not in topics:
            topics.append(key)
            folders.extend(known_topics[key])
    whole = [c for c in every if c.name in names]
    if voice_only:  # topic folders hold facts and other people's material, never your voice
        return Scope([c for c in whole if c.voice])
    return Scope(whole, tuple(topics), tuple(folders))


def resolve_collections(settings: Settings, within: Iterable[str] = (), voice_only: bool = False) -> list[Collection]:
    """The collections a search covers; a topic counts as the collections its folders are in."""
    scope = resolve_scope(settings, within, voice_only)
    every = collections(settings)
    holders = {
        c.name for c in every for folder in scope.folders if folder.startswith(settings.relative(c.root) + "/")
    }
    return [c for c in every if c in scope.whole or c.name in holders]


def indexed_files(settings: Settings, collection: Collection) -> Iterator[Path]:
    skip = NOT_INDEXED.get(collection.name, frozenset())
    for path in iter_files(collection.root, recursive=collection.recursive):
        if not is_readable(path):
            continue  # images: their same-name .md note is indexed instead
        if path.parent == collection.root and path.name.lower() in skip:
            continue
        yield path


# --------------------------------------------------------------------------- the database


def database_path(settings: Settings) -> Path:
    return settings.paths.search_index / DB_NAME


def _connect(path: Path) -> sqlite3.Connection:
    """Open the index, creating (or re-creating) the tables when needed. The index is
    generated, so a damaged or outdated one is simply rebuilt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.stat().st_size and not _is_sqlite(path):
        path.unlink()
    # Parallel subagents search at once: wait for another process's write instead of failing.
    conn = sqlite3.connect(path, timeout=_BUSY_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
    except sqlite3.DatabaseError as exc:
        if _is_busy(exc):
            conn.close()
            raise  # locked by another search, not damaged: never rebuild over it
        row = None
    if row is None or row[0] != SCHEMA_VERSION:
        try:
            _create_tables(conn)
        except sqlite3.DatabaseError as exc:
            conn.close()
            if _is_busy(exc):
                raise
            path.unlink(missing_ok=True)
            conn = sqlite3.connect(path, timeout=_BUSY_SECONDS)
            conn.row_factory = sqlite3.Row
            _create_tables(conn)
    return conn


_BUSY_SECONDS = 60


def _is_busy(exc: sqlite3.DatabaseError) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and any(word in str(exc).lower() for word in ("locked", "busy"))


def _is_sqlite(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle.read(16) == b"SQLite format 3\x00"


def _create_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP TABLE IF EXISTS meta;
        DROP TABLE IF EXISTS files;
        DROP TABLE IF EXISTS chunks;
        DROP TABLE IF EXISTS chunk_text;
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE files (
            path TEXT PRIMARY KEY, collection TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL, chunks INTEGER NOT NULL, words INTEGER NOT NULL,
            text_hash TEXT, problem TEXT
        );
        CREATE TABLE chunks (
            id INTEGER PRIMARY KEY, path TEXT NOT NULL, collection TEXT NOT NULL, kind TEXT NOT NULL,
            heading TEXT NOT NULL, line_start INTEGER NOT NULL, line_end INTEGER NOT NULL,
            page INTEGER, read_path TEXT NOT NULL
        );
        CREATE INDEX chunks_by_path ON chunks (path);
        CREATE VIRTUAL TABLE chunk_text USING fts5(
            heading, context, body, tokenize = 'porter unicode61 remove_diacritics 2'
        );
        """
    )
    conn.execute("INSERT INTO meta (key, value) VALUES ('schema', ?)", (SCHEMA_VERSION,))
    conn.commit()


# --------------------------------------------------------------------------- building


@dataclass
class RefreshReport:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    problems: list[tuple[str, str]] = field(default_factory=list)  # files that changed and can't be read well
    unchanged: int = 0
    files: int = 0
    chunks: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated or self.removed)

    def touched(self, prefix: str) -> bool:
        """True if any added, updated or removed file starts with prefix (e.g. "knowledge/")."""
        return any(path.startswith(prefix) for path in (*self.added, *self.updated, *self.removed))


def refresh(settings: Settings, *, rebuild: bool = False) -> RefreshReport:
    """Bring the index up to date: read new and changed files, forget deleted ones."""
    db = database_path(settings)
    if rebuild and db.exists():
        db.unlink()
    report = RefreshReport()
    with closing(_connect(db)) as conn:
        wanted: dict[str, tuple[Collection, Path]] = {}
        for collection in collections(settings):
            for path in indexed_files(settings, collection):
                wanted.setdefault(settings.relative(path), (collection, path))
        known = {row["path"]: row for row in conn.execute("SELECT path, collection, mtime_ns, size FROM files")}

        for relative in sorted(known.keys() - wanted.keys()):
            _forget(conn, relative)
            report.removed.append(relative)

        for relative, (collection, path) in sorted(wanted.items()):
            stat = path.stat()
            row = known.get(relative)
            if (
                row is not None
                and row["collection"] == collection.name
                and row["mtime_ns"] == stat.st_mtime_ns
                and row["size"] == stat.st_size
            ):
                report.unchanged += 1
                continue
            _forget(conn, relative)
            problem = _add_file(conn, settings, collection, path, relative, stat)
            (report.updated if row is not None else report.added).append(relative)
            if problem:
                report.problems.append((relative, problem))
        conn.commit()
        report.files = conn.execute("SELECT count(*) FROM files").fetchone()[0]
        report.chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    return report


def _forget(conn: sqlite3.Connection, relative: str) -> None:
    conn.execute("DELETE FROM chunk_text WHERE rowid IN (SELECT id FROM chunks WHERE path = ?)", (relative,))
    conn.execute("DELETE FROM chunks WHERE path = ?", (relative,))
    conn.execute("DELETE FROM files WHERE path = ?", (relative,))


def _add_file(
    conn: sqlite3.Connection,
    settings: Settings,
    collection: Collection,
    path: Path,
    relative: str,
    stat: os.stat_result,
) -> str | None:
    """Index one file. Returns a problem to report, if any."""
    problem: str | None = None
    try:
        text, read_path = readable_text(settings, path)
    except (ReadError, OSError, UnicodeDecodeError) as exc:
        conn.execute(
            "INSERT INTO files VALUES (?, ?, ?, ?, 0, 0, NULL, ?)",
            (relative, collection.name, stat.st_mtime_ns, stat.st_size, f"can't read it: {exc}"),
        )
        return f"can't read it: {exc}"

    folder = path.parent.name if path.parent != collection.root else ""
    if path.suffix.lower() in TEXT_EXTENSIONS:
        keep_intro = collection.name not in ("knowledge", "library")  # their intros are in the catalog
        document = chunk_markdown(text, title_from_name(path.stem), folder, keep_intro=keep_intro)
    else:
        document = chunk_plain(text, title_from_name(path.stem), folder)
    words = sum(len(chunk.body.split()) for chunk in document.chunks)
    if words == 0 and path.suffix.lower() not in TEXT_EXTENSIONS:
        problem = "no text found (scanned images?); Claude can read it with its Read tool instead"

    kind = "raw" if collection.raw_originals and path.suffix.lower() not in MARKDOWN else "doc"
    read_label = settings.relative(read_path)
    _insert_chunks(conn, document, relative, collection.name, kind, read_label)
    conn.execute(
        "INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            relative,
            collection.name,
            stat.st_mtime_ns,
            stat.st_size,
            len(document.chunks),
            words,
            text_hash(text),
            problem,
        ),
    )
    return problem


def _insert_chunks(
    conn: sqlite3.Connection, document: Document, relative: str, collection: str, kind: str, read_path: str
) -> None:
    for chunk in document.chunks:
        cursor = conn.execute(
            "INSERT INTO chunks (path, collection, kind, heading, line_start, line_end, page, read_path)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (relative, collection, kind, chunk.heading, chunk.line_start, chunk.line_end, chunk.page, read_path),
        )
        conn.execute(
            "INSERT INTO chunk_text (rowid, heading, context, body) VALUES (?, ?, ?, ?)",
            (cursor.lastrowid, chunk.heading, document.context, chunk.body),
        )


def text_hash(text: str) -> str:
    """Fingerprint of a text that ignores case and spacing, for spotting duplicate resources."""
    normalized = " ".join(text.lower().split())
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IndexStats:
    built: bool
    files: int = 0
    chunks: int = 0
    words: int = 0
    by_collection: dict[str, int] = field(default_factory=dict)
    problems: tuple[tuple[str, str], ...] = ()


def index_stats(settings: Settings) -> IndexStats:
    """What's in the index, without updating it."""
    db = database_path(settings)
    if not db.is_file():
        return IndexStats(built=False)
    with closing(_connect(db)) as conn:
        files, words = conn.execute("SELECT count(*), coalesce(sum(words), 0) FROM files").fetchone()
        chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        by_collection = {
            row["collection"]: row["n"]
            for row in conn.execute("SELECT collection, count(*) AS n FROM files GROUP BY collection ORDER BY collection")
        }
        problems = tuple(
            (row["path"], row["problem"])
            for row in conn.execute("SELECT path, problem FROM files WHERE problem IS NOT NULL ORDER BY path")
        )
    return IndexStats(True, files, chunks, words, by_collection, problems)


def duplicates_of(settings: Settings, path: Path) -> list[str]:
    """Indexed files whose text is the same as this file's (ignoring case and spacing)."""
    db = database_path(settings)
    if not db.is_file():
        return []
    text, _ = readable_text(settings, path)
    relative = settings.relative(path)
    with closing(_connect(db)) as conn:
        rows = conn.execute("SELECT path FROM files WHERE text_hash = ? AND path != ?", (text_hash(text), relative))
        return [row["path"] for row in rows]


# --------------------------------------------------------------------------- searching


@dataclass(frozen=True)
class Hit:
    path: str
    collection: str
    label: str
    kind: str  # "doc", or "raw" for an original (PDF...) in research/resources
    heading: str
    line_start: int
    line_end: int
    page: int | None
    read_path: str  # the file to read: the original, or the cached text of a PDF/Word file
    snippet: str
    body: str


@dataclass
class SearchResult:
    query: str
    terms: list[str]
    hits: list[Hit]
    total: int
    searched: list[Collection]  # whole collections; topic folders are in `topics`
    include_raw: bool
    topics: tuple[str, ...] = ()


def build_match(query: str, synonyms: Iterable[Iterable[str]] = ()) -> tuple[str, list[str]]:
    """An FTS5 query from plain words: each word or "quoted phrase" OR'ed together, ranked by
    BM25, plus the synonyms of anything in the query. Every term is quoted, so characters like
    / - : * in the query can't break the search syntax."""
    phrases = [" ".join(_WORD.findall(p.lower())) for p in _PHRASE.findall(query)]
    loose = _PHRASE.sub(" ", query)
    words = [w for w in (w.lower() for w in _WORD.findall(loose)) if w not in STOPWORDS and (len(w) > 1 or w.isdigit())]
    terms = [p for p in phrases if p] + words

    all_tokens = [t.lower() for t in _WORD.findall(query)]
    for group in synonyms:
        members = [" ".join(_WORD.findall(member.lower())) for member in group]
        members = [m for m in members if m]
        if any(_contains(all_tokens, member.split()) for member in members):
            terms.extend(members)

    unique = list(dict.fromkeys(terms))
    return " OR ".join(f'"{term}"' for term in unique), unique


def _contains(tokens: list[str], phrase: list[str]) -> bool:
    size = len(phrase)
    return any(tokens[i : i + size] == phrase for i in range(len(tokens) - size + 1))


def search(
    settings: Settings,
    query: str,
    *,
    within: Iterable[str] = (),
    voice_only: bool = False,
    include_raw: bool = False,
    limit: int | None = None,
    refresh_first: bool = True,
) -> SearchResult:
    """The best-matching pieces, best first, with the lines to read."""
    scope = resolve_scope(settings, within, voice_only)
    limit = limit or settings.search.results
    match, terms = build_match(query, settings.search.synonyms)
    result = SearchResult(query, terms, [], 0, scope.whole, include_raw, scope.topics)
    if not match or not (scope.whole or scope.folders):
        return result
    if refresh_first:
        refresh(settings)
    db = database_path(settings)
    if not db.is_file():
        return result

    labels = {c.name: c.label for c in collections(settings)}
    clauses: list[str] = []
    params: list[object] = [match]
    if scope.whole:
        clauses.append(f"c.collection IN ({', '.join('?' for _ in scope.whole)})")
        params.extend(c.name for c in scope.whole)
    for folder in scope.folders:
        clauses.append("substr(c.path, 1, ?) = ?")
        params.extend([len(folder), folder])
    where = f"chunk_text MATCH ? AND ({' OR '.join(clauses)})"
    if not include_raw:
        where += " AND c.kind != 'raw'"

    with closing(_connect(db)) as conn:
        result.total = conn.execute(
            f"SELECT count(*) FROM chunk_text JOIN chunks c ON c.id = chunk_text.rowid WHERE {where}", params
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT c.path, c.collection, c.kind, c.heading, c.line_start, c.line_end, c.page, c.read_path,"
            " snippet(chunk_text, 2, '[', ']', ' … ', 16) AS snippet, chunk_text.body AS body"
            f" FROM chunk_text JOIN chunks c ON c.id = chunk_text.rowid WHERE {where}"
            " ORDER BY bm25(chunk_text, 6.0, 2.0, 1.0) LIMIT ?",
            [*params, limit * 4],
        ).fetchall()

    per_file: Counter[str] = Counter()
    for row in rows:
        if per_file[row["path"]] >= PER_FILE:
            continue
        per_file[row["path"]] += 1
        result.hits.append(
            Hit(
                path=row["path"],
                collection=row["collection"],
                label=labels[row["collection"]],
                kind=row["kind"],
                heading=row["heading"],
                line_start=row["line_start"],
                line_end=row["line_end"],
                page=row["page"],
                read_path=row["read_path"],
                snippet=" ".join(row["snippet"].split()),
                body=row["body"],
            )
        )
        if len(result.hits) >= limit:
            break
    return result


def key_terms(text: str, count: int = 8) -> list[str]:
    """The most frequent meaningful words of a text: a cheap way to ask "what's this about?"."""
    words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9'-]{3,}", text)]
    counts = Counter(w for w in words if w not in STOPWORDS)
    return [word for word, _ in counts.most_common(count)]
