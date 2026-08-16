"""PostgreSQL log analysis: tail the log on a remote pgnode, summarise the
event mix (FATAL/ERROR/WARNING/connection/slow-query) into a compact dict,
and ask Ollama for a single risk report with crit/warn/ok findings +
suggestions.

Mirrors the pg_collector AI Analyze pattern:
* fetch a larger window than the default `/logs/postgres` (5 000 lines
  instead of 200 — enough to spot patterns)
* summarise with regex (counts + distinct error message + a small sample
  of standout lines) to keep the LLM prompt under ~16 KB
* prompt the model for STRICT JSON, with `_extract_json` fallback
* cap at `num_predict: 4096`, `temperature: 0.2`
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter
from typing import Optional

import httpx

from . import chatbot_backend as chatbot
from . import hosts as hosts_mod
from .ssh_client import ssh_run
from .hosts import find_host, with_defaults


# Same hard ceiling as pg_collector — local llama3 stops at one word if
# the user-prompt exceeds ~20k characters, so we cap at 16 KB.
_PROMPT_BUDGET = 16_000
_DEFAULT_LINES = 5000


# ----- log discovery -------------------------------------------------------

# Each entry is a glob expression.  The first glob that resolves to at
# least one readable file is used.  We always run under
# `sudo -u postgres bash -lc` so files owned by the postgres user
# (e.g. /var/lib/pgsql/17/data/log/postgresql-*.log) are readable.
_CANDIDATE_GLOBS = [
    "/var/lib/pgsql/17/data/log/postgresql-*.log",  # PGDG 17 (Alma/RHEL)
    "/var/lib/pgsql/16/data/log/postgresql-*.log",  # PGDG 16
    "/var/lib/pgsql/15/data/log/postgresql-*.log",  # PGDG 15
    "/var/lib/pgsql/14/data/log/postgresql-*.log",  # PGDG 14
    "/var/lib/pgsql/data/log/postgresql-*.log",     # default upstream
    "/var/log/postgresql/postgresql-*.log",         # Debian/Ubuntu
    "/var/log/pgsql/*.log",                         # generic
]


def _log_discovery_command() -> str:
    """Return a shell snippet that prints `==FILE==<path>` for the first
    matching log glob, then the actual `tail -n <lines>` content.

    The snippet is run by the caller inside `sudo -u postgres bash -lc`.
    We iterate in version order (newest first) and `ls -1t` sorts newest
    first within a directory.  We also try multiple PGDG version dirs
    explicitly so a node with multiple installed versions still picks
    the active one.
    """
    globs = " ".join(f"'{g}'" for g in _CANDIDATE_GLOBS)
    return (
        f"for g in {globs}; do "
        f"  f=$(ls -1t $g 2>/dev/null | head -1); "
        f"  if [ -n \"$f\" ] && [ -r \"$f\" ]; then "
        f"    echo \"==FILE==$f\"; tail -n __TAIL__ \"$f\"; break; "
        f"  fi; "
        f"done; "
        f"if [ -z \"$f\" ]; then "
        f"  echo 'No matching log file found among:'; "
        f"  printf '  %s\\n' {globs}; "
        f"fi"
    )


# ----- log fetching --------------------------------------------------------

async def _fetch_log(host: str, lines: int) -> dict:
    """Tail the most recent PG log on `host` (as postgres user).

    Returns { host, log_file, lines_requested, content, exit_code }.
    """
    info = find_host(host) or with_defaults({"host": host, "name": host})
    cmd = _log_discovery_command().replace("__TAIL__", str(int(lines)))
    # run as postgres so the read isn't blocked by 0600 perms.
    # shlex.quote() the inner command so the outer sudo+bash don't mangle
    # the embedded quotes / dollar signs.
    import shlex
    full = "sudo -n -u postgres bash -lc " + shlex.quote(cmd)
    res = await ssh_run(info["host"], full, info["user"], info["port"],
                        info["key"], timeout=60)
    body = res["stdout"] or ""
    file_marker: Optional[str] = None
    for line in body.splitlines():
        if line.startswith("==FILE=="):
            file_marker = line.replace("==FILE==", "").strip()
            body = body.split(line, 1)[1] if line in body else body
            break
    return {
        "host": info["host"],
        "log_file": file_marker,
        "lines_requested": lines,
        "content": body,
        "exit_code": res.get("exit_code", 0),
        "stderr": (res.get("stderr") or "")[:400],
    }


# ----- log summarisation ---------------------------------------------------

# A small set of regex helpers — we run them on the raw log line so the
# "summarise" phase is purely lexical (no SQL).  The summarise output is
# what gets sent to the LLM.
_RE_FATAL     = re.compile(r"\bFATAL:\s*(.{0,180})")
_RE_ERROR     = re.compile(r"\bERROR:\s*(.{0,180})")
_RE_WARNING   = re.compile(r"\bWARNING:\s*(.{0,180})")
_RE_DURATION  = re.compile(r"\bduration:\s*([0-9.]+)\s*ms\s+(?:statement:|execute\s\S+:\s)(.{0,180})")
_RE_AUTOVAC   = re.compile(r"automatic (vacuum|analyze) of table \"([^\"]+)\.([^\"]+)\.([^\"]+)\":")
_RE_CHECKPT   = re.compile(r"checkpoint (?:complete|starting):")
_RE_CONN_AUTH = re.compile(r"connection authorized:\s*user=(\S+)\s+database=(\S+)")
_RE_CONN_RJCT = re.compile(r"connection received:\s*host=(\S+?)(?:\s+port=\d+)?\s*$")
_RE_PANIC     = re.compile(r"\bPANIC:\s*(.{0,180})", re.I)
_RE_REPLICATOR = re.compile(r'replication\s+replicator\b|"replicator"', re.I)


def _classify_line(line: str) -> Optional[str]:
    """Return the most severe event class a log line matches, or None."""
    if _RE_PANIC.search(line):   return "PANIC"
    if _RE_FATAL.search(line):   return "FATAL"
    if _RE_ERROR.search(line):   return "ERROR"
    if _RE_WARNING.search(line): return "WARNING"
    return None


def _normalise_message(msg: str) -> str:
    """Normalise a log message by stripping volatile bits (numbers, PIDs,
    OIDs) so distinct events with the same root cause collapse to a
    single bucket.  e.g. `column "x" does not exist at character 31` and
    `column "x" does not exist at character 47` → one bucket."""
    s = msg
    s = re.sub(r"\b[0-9]{2,}\b", "#", s)            # numbers
    s = re.sub(r'"[^"]{0,40}"', '"?"', s)           # quoted identifiers
    s = re.sub(r"character\s+#", "character #", s)  # position
    s = re.sub(r"\s+at\s+character\s+#", " at char #", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:160]


def _summarise_log(content: str) -> dict:
    """Reduce a raw log blob to a compact, model-friendly summary.

    Returns a dict with:
        total_lines, truncated, fatal_count, error_count, warning_count,
        panic_count, slow_query_count, autovacuum_count, checkpoint_count,
        connection_authorized_count, top_errors (list of {message, count,
        sample}), top_fatals, slow_queries (top by duration),
        autovacuum_tables, sample_standout (a handful of representative
        lines for the model to cite).
    """
    lines = content.splitlines()
    total = len(lines)
    counters: Counter[str] = Counter()
    fatals: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    warnings: Counter[str] = Counter()
    slow: list[tuple[float, str]] = []          # (ms, statement excerpt)
    autovac_tables: Counter[str] = Counter()
    autovac_count = 0
    checkpoint_count = 0
    conn_auth_count = 0
    sample_standout: list[str] = []

    for ln in lines:
        cls = _classify_line(ln)
        if cls:
            counters[cls] += 1
        if cls == "FATAL":
            m = _RE_FATAL.search(ln)
            if m:
                msg = _normalise_message(m.group(1))
                fatals[msg] += 1
                if len(sample_standout) < 12 and not _RE_REPLICATOR.search(ln):
                    sample_standout.append(ln[:240])
        elif cls == "ERROR":
            m = _RE_ERROR.search(ln)
            if m:
                msg = _normalise_message(m.group(1))
                errors[msg] += 1
                if len(sample_standout) < 12 and not _RE_REPLICATOR.search(ln):
                    sample_standout.append(ln[:240])
        elif cls == "WARNING":
            m = _RE_WARNING.search(ln)
            if m:
                msg = _normalise_message(m.group(1))
                warnings[msg] += 1
        if _RE_PANIC.search(ln):
            counters["PANIC"] += 1
        md = _RE_DURATION.search(ln)
        if md:
            try:
                ms = float(md.group(1))
            except ValueError:
                ms = 0.0
            slow.append((ms, md.group(2).strip()))
        ma = _RE_AUTOVAC.search(ln)
        if ma:
            autovac_count += 1
            autovac_tables[f"{ma.group(3)}.{ma.group(4)}"] += 1
        if _RE_CHECKPT.search(ln):
            checkpoint_count += 1
        if _RE_CONN_AUTH.search(ln):
            conn_auth_count += 1

    # top 5 slowest queries
    slow.sort(key=lambda x: x[0], reverse=True)
    top_slow = [{"duration_ms": round(ms, 1), "statement": stmt[:180]}
                for ms, stmt in slow[:5] if ms > 0]

    return {
        "total_lines": total,
        "fatal_count": counters.get("FATAL", 0),
        "error_count": counters.get("ERROR", 0),
        "warning_count": counters.get("WARNING", 0),
        "panic_count":  counters.get("PANIC", 0),
        "slow_query_count": len(slow),
        "autovacuum_count": autovac_count,
        "checkpoint_count": checkpoint_count,
        "connection_authorized_count": conn_auth_count,
        "top_fatals":  [{"message": m, "count": c} for m, c in fatals.most_common(5)],
        "top_errors":  [{"message": m, "count": c} for m, c in errors.most_common(8)],
        "top_warnings":[{"message": m, "count": c} for m, c in warnings.most_common(5)],
        "top_slow_queries": top_slow,
        "top_autovacuum_tables": [{"table": t, "count": c}
                                  for t, c in autovac_tables.most_common(5)],
        "sample_lines": sample_standout,
    }


# ----- model I/O -----------------------------------------------------------

_SYSTEM_PROMPT = (
    "You are a senior PostgreSQL DBA reviewing the recent PostgreSQL server log "
    "for a single host. You will be given a JSON summary of FATAL / ERROR / "
    "WARNING / PANIC events, slow queries, autovacuum runs, and a small sample "
    "of standout log lines. Your job is to produce a STRICT JSON object with "
    "this exact shape and NOTHING else (no prose, no markdown, no code fences):\n\n"
    "{\n"
    '  "summary": "<2-4 sentence executive summary of the most important issues in this log>",\n'
    '  "findings": [\n'
    '    {\n'
    '      "level": "crit" | "warn" | "ok",\n'
    '      "title": "<short headline>",\n'
    '      "detail": "<1-2 sentence explanation citing counts or example messages>",\n'
    '      "category": "<one of: auth, replication, sql_error, config, vacuum, performance, connection, other>"\n'
    "    }\n"
    "  ],\n"
    '  "suggestions": [\n'
    '    {\n'
    '      "title": "<what to do>",\n'
    '      "detail": "<why and how>",\n'
    '      "command": "<safe SQL, config change, or empty>"\n'
    "    }\n"
    "  ]\n"
    "}\n\n"
    "Categorisation rules:\n"
    "- crit = active outage / data loss risk.  Examples: PANIC lines; FATAL "
    "  authentication failures on the replication user that would break "
    "streaming replication; FATAL shutdown of postmaster; FATAL: database "
    "system is starting up (cluster crash loop); FATAL: could not open "
    "relation mapping file; many FATAL: out of memory; FATAL: connection "
    "limit exceeded for non-superuser; FATAL: role \"X\" does not exist on "
    "the primary.\n"
    "- warn = performance / hygiene problems.  Examples: missing extension "
    "  (pg_stat_statements does not exist); repeated permission/syntax errors "
    "from a client; many slow queries above 5 s; CHECKPOINT too frequent; "
    "  no autovacuum runs in the window when the cluster has write traffic; "
    "excessive connection churn.\n"
    "- ok = things that look healthy and worth confirming (cluster started "
    "  cleanly, autovacuum running, checkpoints completing, replication user "
    "  authenticating successfully once the password issue is fixed, etc.).\n"
    "- Group identical errors: cite counts when available.\n"
    "- The top 1-2 most frequent errors/fatals should each be their own "
    "finding — don't lump them into a generic 'errors' finding.\n"
    "- Maximum 20 findings total; maximum 8 suggestions.\n"
    "- Sort findings: crit first, then warn, then ok.\n"
    "- For suggestions prefer safe, reversible changes (raise log verbosity, "
    "  configure pg_hba.conf, fix application query, add pg_stat_statements, "
    "tune autovacuum_naptime).  Never recommend destructive actions.\n"
    "- If the log looks completely clean, return a short summary and a few "
    "  ok-level findings — do not invent problems.\n"
    "- Output ONLY the JSON object, with no commentary."
)


def _extract_json(text: str):
    """Pull the first JSON object out of `text`, even if it's wrapped in
    ```json … ``` fences.  Returns the parsed value or None."""
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```\s*$", "", s)
    try:
        return json.loads(s)
    except Exception:
        pass
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


# ----- public entry point --------------------------------------------------

async def analyze_log(
    host: str,
    lines: int = _DEFAULT_LINES,
    model: Optional[str] = None,
) -> dict:
    """Fetch the most recent `lines` of the PG log on `host`, summarise
    it, ask Ollama for a single risk report, and return both the raw
    summary and the parsed report."""
    started = time.time()
    fetch = await _fetch_log(host, lines)
    if not fetch.get("log_file"):
        return {
            "ok": False,
            "host": host,
            "error": fetch.get("content") or "no log file found",
            "stderr": fetch.get("stderr", ""),
            "log_file": None,
            "elapsed_s": round(time.time() - started, 1),
        }
    summary = _summarise_log(fetch.get("content") or "")

    # Build a *slim* payload for the LLM.  Top-list members are already
    # capped at 5-8; we still cap each list's per-element length so the
    # total stays small.
    def _shrink(s, n=4000):
        return s if len(s) <= n else s[:n] + "…"

    payload = {
        "host": host,
        "log_file": fetch["log_file"],
        "lines_requested": fetch["lines_requested"],
        "summary": summary,
        "sample_lines": [l for l in (summary.get("sample_lines") or [])[:6]],
    }
    payload_json = json.dumps(payload, default=str)
    if len(payload_json) > _PROMPT_BUDGET:
        # Fallback: drop the raw sample lines first, then the slow-query
        # list, then the top_errors list — keep counts so the model can
        # still see the shape of the log.
        payload.pop("sample_lines", None)
        payload_json = json.dumps(payload, default=str)
    if len(payload_json) > _PROMPT_BUDGET:
        summary.pop("top_slow_queries", None)
        summary.pop("top_autovacuum_tables", None)
        payload["summary"] = summary
        payload_json = json.dumps(payload, default=str)
    if len(payload_json) > _PROMPT_BUDGET:
        summary["top_errors"] = summary.get("top_errors", [])[:3]
        summary["top_fatals"] = summary.get("top_fatals", [])[:2]
        payload["summary"] = summary
        payload_json = json.dumps(payload, default=str)

    chosen_model = model or "llama3:latest"
    try:
        async with httpx.AsyncClient(timeout=300.0) as c:
            r = await c.post(
                f"{chatbot.OLLAMA_BASE_URL}/api/chat",
                json={
                    "model": chosen_model,
                    "stream": False,
                    "options": {"num_predict": 4096, "temperature": 0.2},
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user",   "content": payload_json},
                    ],
                },
            )
            r.raise_for_status()
            data = r.json()
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "host": host,
            "log_file": fetch["log_file"],
            "error": f"Ollama call failed: {type(e).__name__}: {e}",
            "summary": summary,
            "elapsed_s": round(time.time() - started, 1),
            "model": chosen_model,
        }

    content = (data.get("message", {}) or {}).get("content", "").strip()
    parsed = _extract_json(content)
    if parsed is None:
        return {
            "ok": False,
            "host": host,
            "log_file": fetch["log_file"],
            "error": "model did not return valid JSON",
            "raw": content[:4000],
            "summary": summary,
            "elapsed_s": round(time.time() - started, 1),
            "model": chosen_model,
        }

    findings    = parsed.get("findings") or []
    suggestions = parsed.get("suggestions") or []
    if not isinstance(findings, list):    findings = []
    if not isinstance(suggestions, list): suggestions = []

    return {
        "ok": True,
        "host": host,
        "log_file": fetch["log_file"],
        "lines_requested": fetch["lines_requested"],
        "model": chosen_model,
        "elapsed_s": round(time.time() - started, 1),
        "summary": summary,
        "summary_text": str(parsed.get("summary") or ""),
        "findings": findings,
        "suggestions": suggestions,
    }
