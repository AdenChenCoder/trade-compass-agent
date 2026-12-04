from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from os import sep
from pathlib import Path


_FTS5_OPERATORS = {"AND", "OR", "NOT", "NEAR"}
_CJK_RANGE = re.compile(
    r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff"
    r"\U00020000-\U0002a6df\U0002a700-\U0002ebef]"
)
_PUNCT_ONLY = re.compile(r"^[\s\W]+$")


def _security_code_pattern(query: str) -> re.Pattern[str] | None:
    if re.fullmatch(r"[0-9]{6}", query):
        return re.compile(rf"(?<![0-9]){query}(?![0-9])")
    return None


def _source_mtime(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _sanitize_fts5_query(raw: str) -> str:
    """Convert a raw user query into a safe FTS5 query.

    Handles:
    - Embedded double-quotes (escaped as "")
    - FTS5 operators (AND/OR/NOT/NEAR) stripped
    - CJK text without spaces: split into overlapping bigrams
    - Pure punctuation / empty input → empty string
    """
    raw = raw.strip()
    if not raw or _PUNCT_ONLY.match(raw):
        return ""

    tokens = raw.split()
    quoted: list[str] = []
    for t in tokens:
        t = t.strip()
        if not t:
            continue
        if t.upper() in _FTS5_OPERATORS:
            continue
        escaped = t.replace('"', '""')
        if not _CJK_RANGE.search(escaped) or len(escaped) <= 2:
            quoted.append(f'"{escaped}"')
        else:
            bigrams = [escaped[i : i + 2] for i in range(len(escaped) - 1)]
            quoted.extend(f'"{bg}"' for bg in bigrams)

    if not quoted:
        return ""
    broad = " OR ".join(quoted)
    dates = []
    for value in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", raw):
        try:
            date.fromisoformat(value)
        except ValueError:
            continue
        dates.append(f'"{value}"')
    # Explicit dates constrain recall. Other words still affect ranking, and
    # multi-date comparisons can retrieve either date without deleting history.
    return f'({" OR ".join(dict.fromkeys(dates))}) AND ({broad})' if dates else broad


@dataclass(frozen=True)
class MemorySearchHit:
    scope: str
    content: str
    path: str
    rank: float


class MemorySearchIndex:
    """Optional FTS index over tree buckets (``chunks.db``)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    scope,
                    content,
                    path UNINDEXED
                )
                """
            )
            conn.commit()

    def index_file(self, scope: str, content: str, path: Path) -> None:
        self.index_chunks(scope, [content], path)

    def index_chunks(self, scope: str, contents: list[str], path: Path) -> None:
        """Atomically replace the searchable projection of one durable source."""
        with self._connect() as conn:
            conn.execute("DELETE FROM chunks_fts WHERE path = ?", (str(path),))
            conn.executemany(
                "INSERT INTO chunks_fts(scope, content, path) VALUES (?, ?, ?)",
                ((scope, content, str(path)) for content in contents),
            )
            conn.commit()

    def search(self, query: str, *, limit: int = 8, exclude_tree: Path | None = None) -> list[MemorySearchHit]:
        q = query.strip()
        if not q:
            return []
        fts_q = _sanitize_fts5_query(q)
        if not fts_q:
            return []
        try:
            with self._connect() as conn:
                if code := _security_code_pattern(q):
                    # unicode61 treats a code next to Chinese text as part of
                    # the same token. Check digit boundaries on the original text.
                    conn.create_function("contains_security_code", 1, lambda value: bool(code.search(value or "")),
                                         deterministic=True)
                    sql = ("SELECT scope, content, path FROM chunks_fts WHERE instr(content, ?) > 0 "
                           "AND contains_security_code(content)")
                    parameters = [q]
                    order = "rowid DESC"
                    if exclude_tree is not None:
                        # For code lookups, tree Markdown is supplied by the durable scan.
                        # Apply that exclusion before limiting so old projections cannot hide reflections.
                        prefix = str(exclude_tree) + sep
                        sql += " AND scope != 'knowledge' AND substr(path, 1, ?) != ?"
                        parameters.extend((len(prefix), prefix))
                        mtimes = {}

                        def indexed_mtime(path: str) -> int:
                            if path not in mtimes:
                                mtimes[path] = _source_mtime(Path(path))
                            return mtimes[path]

                        conn.create_function("source_mtime", 1, indexed_mtime, deterministic=True)
                        order = "source_mtime(path) DESC, rowid DESC"
                    rows = conn.execute(f"{sql} ORDER BY {order} LIMIT ?", (*parameters, limit)).fetchall()
                    return [MemorySearchHit(row["scope"], row["content"], row["path"], 0.0) for row in rows]
                # The default tokenizer does not split Chinese into bigrams.
                # Keep an exact phrase ahead of unrelated broad OR matches.
                exact = conn.execute(
                    "SELECT scope, content, path, 0.0 AS rank FROM chunks_fts "
                    "WHERE instr(lower(content), lower(?)) > 0 ORDER BY rowid DESC LIMIT ?",
                    (q, limit),
                ).fetchall() if len(q) >= 2 and _CJK_RANGE.search(q) else []
                # unicode61 stores an unspaced Chinese clause as one token.
                # Match the user's Chinese terms as substrings as well, using
                # the same OR semantics as the FTS query. Keep explicit dates.
                terms = list(dict.fromkeys(t.strip('"') for t in q.split()
                                           if len(t.strip('"')) >= 2 and _CJK_RANGE.search(t)))
                partial = []
                if terms:
                    dates = []
                    for value in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", q):
                        try:
                            date.fromisoformat(value)
                        except ValueError:
                            continue
                        dates.append(value)
                    matches = ["instr(lower(content), lower(?)) > 0" for _ in terms]
                    date_filter = (" AND (" + " OR ".join("instr(content, ?) > 0" for _ in dates) + ")") if dates else ""
                    partial = conn.execute(
                        "SELECT scope, content, path, 0.0 AS rank FROM chunks_fts WHERE ("
                        + " OR ".join(matches) + ")" + date_filter
                        + " ORDER BY (" + " + ".join(f"({match})" for match in matches) + ") DESC, rowid DESC LIMIT ?",
                        (*terms, *dates, *terms, limit),
                    ).fetchall()
                rows = conn.execute(
                    """
                    SELECT scope, content, path, rank
                    FROM chunks_fts
                    WHERE chunks_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (fts_q, limit + len(exact) if limit >= 0 else limit),
                ).fetchall()
                if exact or partial:
                    seen = set()
                    combined = []
                    for row in [*exact, *partial, *rows]:
                        key = (row["path"], row["content"])
                        if key not in seen:
                            seen.add(key)
                            combined.append(row)
                    rows = combined
                    if limit >= 0:
                        rows = rows[:limit]
        except sqlite3.OperationalError:
            return []
        return [
            MemorySearchHit(
                scope=str(row["scope"]),
                content=str(row["content"]),
                path=str(row["path"]),
                rank=float(row["rank"]),
            )
            for row in rows
        ]


def search_memory_chunks(memory_dir: Path, query: str, *, limit: int = 8) -> list[MemorySearchHit]:
    index = MemorySearchIndex(memory_dir / "tree" / "chunks.db")
    if _security_code_pattern(query.strip()) and limit > 0:
        durable = _fallback_scan(memory_dir, query, limit=limit)
        indexed = index.search(query, limit=limit, exclude_tree=memory_dir / "tree")
        return sorted([*durable, *indexed], key=lambda hit: _source_mtime(Path(hit.path)), reverse=True)[:limit]
    hits = [h for h in index.search(query, limit=limit * 2) if h.scope != "knowledge"]
    if hits:
        return hits[:limit]
    return _fallback_scan(memory_dir, query, limit=limit)


def reindex_memory_vault(memory_dir: Path, *, index_knowledge: bool = False) -> int:
    """Rebuild FTS index from tree buckets, reflections, and optionally KNOWLEDGE."""
    index = MemorySearchIndex(memory_dir / "tree" / "chunks.db")
    with index._connect() as conn:
        conn.execute("DELETE FROM chunks_fts")
        conn.commit()

    count = 0
    tree_root = memory_dir / "tree"
    if tree_root.is_dir():
        for path in sorted(tree_root.rglob("*.md")):
            scope = path.parent.name
            index.index_file(scope, path.read_text(encoding="utf-8"), path)
            count += 1

    reflections_root = memory_dir / "reflections"
    if reflections_root.is_dir():
        for path in sorted(reflections_root.glob("*.md")):
            stem = path.stem
            scope = f"reflection-{stem.split('-')[0]}" if "-" in stem else "reflection"
            index.index_file(scope, path.read_text(encoding="utf-8"), path)
            count += 1

    if reflections_root.is_dir():
        from trade_compass_agent.concurrency import file_transaction
        from trade_compass_agent.ops.reflection import JobReflection

        reflection = JobReflection(memory_dir)
        for path in sorted(reflections_root.glob("*/resolved.jsonl")):
            with file_transaction(path.with_name("pending.resolve.lock")):
                if reflection._index_resolved(path.parent.name, reflection._resolved_records(path.parent.name)):
                    count += 1

    for filename, scope in (("DREAM_DIARY.md", "dream-diary"),):
        path = memory_dir / filename
        if path.is_file():
            index.index_file(scope, path.read_text(encoding="utf-8"), path)
            count += 1

    if index_knowledge:
        knowledge_path = memory_dir / "KNOWLEDGE.md"
        if knowledge_path.is_file():
            index.index_file("knowledge", knowledge_path.read_text(encoding="utf-8"), knowledge_path)
            count += 1

    return count


def _fallback_scan(memory_dir: Path, query: str, *, limit: int) -> list[MemorySearchHit]:
    tree_root = memory_dir / "tree"
    if not tree_root.is_dir():
        return []
    needle = query.strip().lower()
    code = _security_code_pattern(needle)
    results: list[MemorySearchHit] = []
    for path in sorted(tree_root.rglob("*.md"), key=_source_mtime, reverse=True):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        if not (code.search(text) if code else needle in text.lower()):
            continue
        scope = path.parent.name
        # Apply the consumer's explicit size limit after lookup, consistently
        # with indexed hits. A hidden preview must not discard a tail caveat.
        if code:
            from trade_compass_agent.memory.tree.storage import _strip_frontmatter

            text = _strip_frontmatter(text)
        results.append(MemorySearchHit(scope=scope, content=text, path=str(path), rank=0.0))
        if len(results) >= limit:
            break
    return results
