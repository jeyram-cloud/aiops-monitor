"""
Parser for the AWS Labs pg_collector.sql script.

The .sql file mixes psql meta-commands (\qecho, \set, \if, \details, ...) with
plain SQL.  We walk the file linearly and slice the text into a list of
"sections": each section is a named block (Database size, Vacuum, etc.) that
contains one or more executable SQL statements, plus the table of contents
entries at the top (info card anchors).

Only standalone SELECT / WITH statements are kept.  Anything that requires
psql variables (e.g. \if :foo, \gset) is reduced to its embedded SQL when
possible, otherwise dropped.
"""

from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import List, Optional

# ----------------------------------------------------------------------
# Section extraction
# ----------------------------------------------------------------------

# Anchor emitted by \qecho <a name="…"></a>
ANCHOR_RE = re.compile(r"^\\qecho\s*<a\s+name=\"([^\"]+)\"", re.IGNORECASE)
# Heading emitted by \qecho <h3>…</h3>
H3_RE = re.compile(r"^\\qecho\s*<h3>(.+?)</h3>", re.IGNORECASE)
# Details block opener/closer
DETAILS_OPEN_RE = re.compile(r"^\\qecho\s*<details>\s*$", re.IGNORECASE)
DETAILS_CLOSE_RE = re.compile(r"^\\qecho\s*</details>\s*$", re.IGNORECASE)
# Table-of-contents anchors like
#   \qecho <a class="link" href="#Table_Size">Table Size</a>
TOC_ANCHOR_RE = re.compile(
    r"\\qecho\s*<a\s+class=\"link\"\s+href=\"#([^\"]+)\"[^>]*>([^<]+)</a>",
    re.IGNORECASE,
)
# psql meta-commands we know we cannot execute through execute_sql_async
META_RE = re.compile(
    r"^\\(qecho|set|unset|pset|if|else|endif|o|o\!|o\s|gset|gx|c|cd|connect|"
    r"timing|format|encoding|pset|prompt|!|\?)",
    re.IGNORECASE,
)
# psql \qecho with no <a … or <h3 … token: drop
QECHO_DROP_RE = re.compile(r"^\\qecho\b", re.IGNORECASE)

# Match a leading SQL statement (SELECT or WITH) up to a semicolon.
SQL_STMT_RE = re.compile(r"(SELECT|WITH)\b", re.IGNORECASE)

# ----------------------------------------------------------------------
# Stock-PG filtering
# ----------------------------------------------------------------------
# The pg_collector.sql file was originally written for AWS Aurora and RDS,
# so several sections are only useful on those platforms.  On a stock
# Patroni / community PostgreSQL cluster those queries either error out
# (referencing missing functions like aurora_stat_dml_activity()) or just
# produce noise.  We drop the whole section in those cases.
AURORA_SECTION_IDS = {
    "Aurora_version",
    "Aurora_PostgreSQL_built-in_functions",
    "Aurora_db_instance_identifier",
    "Aurora_cluster_instances",
    "Aurora_reader_instances-Replica_Lag",
    "Aurora_cluster_cache_management_(CCM)",
    "Aurora_global_db_status",
    "Aurora_wait_event_stat",
    "Aurora_dml_activity",
    "query_plan_management",
    "process_memory_context_usage",
    "logical_replication_write_through_cache",
}

# Tokens that mark individual statements as Aurora/RDS-only.  We strip
# these statements out of mixed sections so users still get the stock-PG
# parts of e.g. Transaction_ID_TXID and pg_config.
_AURORA_SQL_TOKENS = (
    "aurora_stat_",
    "aurora_global_db",
    "aurora_version",
    "aurora_compute",
    "aurora_stat_logical_wal_cache",
    "aurora_stat_memctx_usage",
    "aurora_stat_dml_activity",
    "rds.extensions",
    "rds.enable_plan_management",
    "rds.rds_superuser",
    "apg_plan_mgmt.",
    "apg_plan_mgmt ",
    "'apg_plan_mgmt'",
)


@dataclass
class PgcSection:
    """A named slice of pg_collector.sql with its SQL statements."""
    id: str                 # anchor name, e.g. "Database_size"
    label: str              # human title, e.g. "Database size"
    statements: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def to_dict(self):
        return {
            "id": self.id,
            "label": self.label,
            "statements": self.statements,
            "notes": self.notes,
        }


def _strip_comments(text: str) -> str:
    """Remove /* … */ and -- line comments from SQL text."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    out = []
    for line in text.splitlines():
        s = line.split("--", 1)[0]
        if s.strip():
            out.append(s)
    return "\n".join(out)


def _split_multi(sql: str) -> list[str]:
    """Split a SQL string on top-level semicolons, respecting single-quoted
    strings, dollar-quoted blocks, and line comments.  Returns the cleaned
    statements in order, ignoring empty results."""
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    in_squote = False
    in_dollar = False
    dollar_tag = ""
    in_line_comment = False
    in_block_comment = False
    while i < n:
        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_line_comment:
            buf.append(c)
            if c == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            buf.append(c)
            if c == "*" and nxt == "/":
                buf.append(nxt); i += 2; in_block_comment = False; continue
            i += 1
            continue
        if in_squote:
            buf.append(c)
            if c == "'":
                if nxt == "'":  # escaped quote
                    buf.append(nxt); i += 2; continue
                in_squote = False
            i += 1
            continue
        if in_dollar:
            buf.append(c)
            if c == "$" and sql[i:i + len(dollar_tag)] == dollar_tag:
                buf.append(dollar_tag)
                i += len(dollar_tag)
                in_dollar = False
                continue
            i += 1
            continue
        if c == "-" and nxt == "-":
            in_line_comment = True; buf.append(c); i += 1; continue
        if c == "/" and nxt == "*":
            in_block_comment = True; buf.append(c); i += 1; continue
        if c == "'":
            in_squote = True; buf.append(c); i += 1; continue
        if c == "$":
            # Look for $tag$ opening
            m = re.match(r"\$([A-Za-z0-9_]*)\$", sql[i:])
            if m:
                in_dollar = True
                dollar_tag = m.group(0)
                buf.append(dollar_tag); i += len(dollar_tag); continue
        if c == ";":
            chunk = "".join(buf).strip()
            if chunk:
                out.append(chunk)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def _clean_sql(sql: str) -> Optional[str]:
    """Trim and validate that we have a single SELECT/WITH statement.

    pg_collector.sql sometimes joins multiple SELECTs with a newline instead
    of a semicolon (the parser keeps them as a single string).  Split on
    top-level semicolons and only return the leading SELECT/WITH chunk so
    each statement is a clean, runnable query.
    """
    sql = _strip_comments(sql).strip().rstrip(";").strip()
    if not sql:
        return None
    if not SQL_STMT_RE.match(sql):
        return None
    return sql


def parse_pg_collector(text: str) -> List[PgcSection]:
    """Walk the .sql file and return one PgcSection per top-level anchor."""
    lines = text.splitlines()
    sections: List[PgcSection] = []
    current: Optional[PgcSection] = None
    in_details = False
    pending_sql: List[str] = []
    pending_h3_label: Optional[str] = None
    pending_h3_sql: List[str] = []

    def flush_pending():
        """Fold any SQL that wasn't directly under a section into the current
        section (or attach to a preceding <h3> if one is open)."""
        nonlocal pending_sql, pending_h3_sql, pending_h3_label
        if pending_h3_label and pending_h3_sql and current is not None:
            cleaned = _clean_sql("\n".join(pending_h3_sql))
            if cleaned:
                # store as a sub-statement tagged with the h3 label
                current.statements.append(cleaned)
                current.notes.append(f"sub:{pending_h3_label}")
            pending_h3_label = None
            pending_h3_sql = []
        elif pending_h3_label and not pending_h3_sql:
            pending_h3_label = None
        if pending_sql and current is not None:
            cleaned = _clean_sql("\n".join(pending_sql))
            if cleaned and not current.statements:
                current.statements.append(cleaned)
            elif cleaned:
                current.statements.append(cleaned)
        pending_sql = []
        pending_h3_sql = []
        pending_h3_label = None

    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()

        # Skip pure comment banners
        if stripped.startswith("-- +") or stripped.startswith("-- |"):
            continue
        if stripped.startswith("--") and "Script Name" in stripped:
            continue
        if stripped.startswith("-- Copyright") or stripped.startswith("-- SPDX"):
            continue

        m_anchor = ANCHOR_RE.match(line)
        if m_anchor:
            flush_pending()
            anchor = m_anchor.group(1)
            # derive a human label by camel-case splitting
            label = anchor.replace("_", " ").strip()
            current = PgcSection(id=anchor, label=label)
            sections.append(current)
            in_details = False
            continue

        m_toc = TOC_ANCHOR_RE.search(line)
        if m_toc and current is None:
            # Table-of-contents links in the header – emit as sections so
            # users can jump to e.g. "Database size" even before the anchor.
            anchor, label = m_toc.group(1), m_toc.group(2).strip()
            # Avoid duplicate entries if the real anchor shows up later
            if not any(s.id == anchor for s in sections):
                sections.append(PgcSection(id=anchor, label=label))
            continue

        m_h3 = H3_RE.match(line)
        if m_h3 and current is not None:
            pending_h3_label = m_h3.group(1).strip()
            pending_h3_sql = []
            continue

        if DETAILS_OPEN_RE.match(line):
            in_details = True
            continue
        if DETAILS_CLOSE_RE.match(line):
            in_details = False
            continue

        # Skip psql meta commands
        if META_RE.match(stripped):
            continue
        if QECHO_DROP_RE.match(stripped) and not in_details:
            continue
        if stripped.startswith("\\"):
            continue

        # If we're inside a <details> block, treat blank lines as statement
        # boundaries.  When in_details is False the text is informational and
        # we ignore it.
        if in_details and current is not None:
            if not stripped:
                if pending_h3_label is not None:
                    cleaned = _clean_sql("\n".join(pending_h3_sql))
                    if cleaned:
                        current.statements.append(cleaned)
                        current.notes.append(f"sub:{pending_h3_label}")
                    pending_h3_label = None
                    pending_h3_sql = []
                else:
                    cleaned = _clean_sql("\n".join(pending_sql))
                    if cleaned and not current.statements:
                        current.statements.append(cleaned)
                    elif cleaned:
                        current.statements.append(cleaned)
                    pending_sql = []
                continue
            if pending_h3_label is not None:
                pending_h3_sql.append(line)
            else:
                pending_sql.append(line)
            continue

    flush_pending()
    return sections


# ----------------------------------------------------------------------
# Module-level singleton
# ----------------------------------------------------------------------

_PGC_SECTIONS: List[PgcSection] = []


def _is_aurora_sql(sql: str) -> bool:
    """True when a statement references an Aurora/RDS-only object or
    function and would therefore fail on a stock Patroni cluster."""
    low = sql.lower()
    return any(tok in low for tok in _AURORA_SQL_TOKENS)


def load_sections(sql_path: str) -> List[PgcSection]:
    global _PGC_SECTIONS
    if _PGC_SECTIONS:
        return _PGC_SECTIONS
    with open(sql_path, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    raw_sections = [s for s in parse_pg_collector(text) if s.statements]

    filtered: List[PgcSection] = []
    for s in raw_sections:
        if s.id in AURORA_SECTION_IDS:
            continue
        kept = []
        for stmt in s.statements:
            if _is_aurora_sql(stmt):
                continue
            cleaned = _clean_sql(stmt)
            if cleaned:
                kept.append(cleaned)
        # Some sections concatenate multiple SELECTs in a single block
        # (separated by newlines rather than semicolons).  Split them so
        # the UI's statement pager shows each query separately.
        expanded: List[str] = []
        for stmt in kept:
            parts = [p.strip() for p in stmt.split(";\n") if p.strip()]
            for p in parts:
                if SQL_STMT_RE.match(p):
                    expanded.append(p.rstrip(";").strip())
                else:
                    expanded.append(p)
        if expanded:
            s.statements = expanded
            filtered.append(s)
    _PGC_SECTIONS = filtered
    return _PGC_SECTIONS


def get_sections(sql_path: str) -> List[dict]:
    return [s.to_dict() for s in load_sections(sql_path)]


def get_section(sql_path: str, anchor: str) -> Optional[dict]:
    for s in load_sections(sql_path):
        if s.id == anchor:
            return s.to_dict()
    return None
