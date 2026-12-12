#!/usr/bin/env python3
"""night_page.py — the «what was done overnight» page, built from an append-only log any Producer seat adds to.

    work/agents/state/NIGHT_LOG.jsonl   one JSON object per line
    python tools/night_page.py          -> .runtime/night/index.html

Row: {"id": "p1", "ts": "<ISO time>", "kind": "plan|now|done|ask|pools|note", "title": "...", "text": "...",
      "eta": "optional", "sha": "optional", "closes": "optional id"}
`plan`, `now` and `ask` rows leave the page when a later row has `closes` = their id; a `done` row with `sha` shows how
to revert it; the last `pools` row is the strip on top. A malformed line is skipped and counted.
"""
from __future__ import annotations

import html
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "work" / "agents" / "state" / "NIGHT_LOG.jsonl"
OUT = ROOT / ".runtime" / "night" / "index.html"
KINDS = ("plan", "now", "done", "ask", "pools", "note")


def read_rows(path: Path) -> tuple[list[dict], int]:
    rows: list[dict] = []
    skipped = 0
    if not path.exists():
        return rows, 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(row, dict) or row.get("kind") not in KINDS or not str(row.get("title") or "").strip():
            skipped += 1
            continue
        rows.append(row)
    return rows, skipped


def open_rows(rows: list[dict], kind: str) -> list[dict]:
    closed = {str(r["closes"]) for r in rows if r.get("closes")}
    return [r for r in rows if r["kind"] == kind and str(r.get("id") or "") not in closed]


def esc(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def hhmm(ts: object) -> str:
    """Local wall-clock HH:MM of an ISO timestamp."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except ValueError:
        return ""


def item(row: dict, *, show_time: bool = False, revert: bool = False) -> str:
    tags = []
    if show_time and row.get("ts"):
        tags.append(f'<span class="tag">{esc(hhmm(row["ts"]))}</span>')
    if row.get("eta"):
        tags.append(f'<span class="tag eta">{esc(row["eta"])}</span>')
    if row.get("sha"):
        tags.append(f'<span class="tag sha">{esc(row["sha"])}</span>')
    body = f'<p>{esc(row.get("text"))}</p>' if row.get("text") else ""
    undo = ""
    if revert and row.get("sha"):
        undo = f'<p class="undo">Undo: <code>git revert {esc(row["sha"])}</code></p>'
    return f'<li><div class="head"><h3>{esc(row["title"])}</h3>{"".join(tags)}</div>{body}{undo}</li>'


def block(title: str, rows: list[dict], empty: str, **kw) -> str:
    inner = "".join(item(r, **kw) for r in rows) if rows else f'<li class="empty">{esc(empty)}</li>'
    return f'<section><h2>{esc(title)}<span class="n">{len(rows)}</span></h2><ol>{inner}</ol></section>'


CSS = """
:root{ --bg:#f6f7f9; --card:#ffffff; --ink:#15181d; --mute:#5b6470; --line:#dde1e7; --accent:#1d5fd0; --ok:#1c7a4b; --warn:#9a5b00;
  --font:'IBM Plex Sans','Segoe UI',system-ui,sans-serif; --mono:'IBM Plex Mono',ui-monospace,monospace; color-scheme:light; }
@media (prefers-color-scheme:dark){ :root:not([data-theme="light"]){ --bg:#0f1317; --card:#171c22; --ink:#e8ebef; --mute:#97a1ad; --line:#2a323b; --accent:#6aa3ff; --ok:#5fcf98; --warn:#e3b05b; color-scheme:dark; } }
:root[data-theme="dark"]{ --bg:#0f1317; --card:#171c22; --ink:#e8ebef; --mute:#97a1ad; --line:#2a323b; --accent:#6aa3ff; --ok:#5fcf98; --warn:#e3b05b; color-scheme:dark; }
/* layout: one reading column, summary strip first */
*{ box-sizing:border-box; } html,body{ margin:0; } body{ background:var(--bg); color:var(--ink); font:16px/1.5 var(--font); }
main{ max-width:760px; margin:0 auto; padding:24px 16px 56px; display:flex; flex-direction:column; gap:20px; }
h1{ font-size:1.7rem; line-height:1.2; margin:0; text-wrap:balance; } h2{ font-size:1.1rem; margin:0 0 10px; display:flex; align-items:center; gap:8px; }
h3{ font-size:1rem; margin:0; font-weight:600; } p{ margin:4px 0 0; } .sub{ color:var(--mute); margin:6px 0 0; }
.n{ font:600 .78rem var(--font); color:var(--mute); border:1px solid var(--line); border-radius:99px; padding:0 8px; }
.strip{ background:var(--card); border:1px solid var(--line); border-left:4px solid var(--accent); border-radius:8px; padding:12px 14px; }
section{ background:var(--card); border:1px solid var(--line); border-radius:8px; padding:16px; } ol{ list-style:none; margin:0; padding:0; display:flex; flex-direction:column; gap:12px; }
li{ padding-top:12px; border-top:1px solid var(--line); } li:first-child{ padding-top:0; border-top:0; }
.head{ display:flex; flex-wrap:wrap; align-items:baseline; gap:6px 8px; } .tag{ font:500 .75rem var(--mono); color:var(--mute); border:1px solid var(--line); border-radius:4px; padding:0 6px; }
.tag.eta{ color:var(--warn); border-color:var(--warn); } .tag.sha{ color:var(--ok); border-color:var(--ok); } .undo{ color:var(--mute); font-size:.9rem; }
code{ font:.88rem var(--mono); } .empty{ color:var(--mute); } footer{ color:var(--mute); font-size:.85rem; }
"""


def render(rows: list[dict], skipped: int = 0) -> str:
    pools = [r for r in rows if r["kind"] == "pools"]
    strip = (f'<div class="strip"><strong>{esc(pools[-1]["title"])}</strong>'
             + (f'<p>{esc(pools[-1].get("text"))}</p>' if pools[-1].get("text") else "") + "</div>") if pools else ""
    stamps = [str(r.get("ts") or "") for r in rows if r.get("ts")]
    updated = max(stamps) if stamps else ""
    done = [r for r in rows if r["kind"] == "done"]
    parts = [
        block("Done", done, "Nothing accepted yet.", show_time=True, revert=True),
        block("Running now", open_rows(rows, "now"), "Nobody is running."),
        block("Night plan", open_rows(rows, "plan"), "Everything planned is done or dropped."),
        block("Questions for you", open_rows(rows, "ask"), "No questions."),
    ]
    notes = [r for r in rows if r["kind"] == "note"]
    if notes:
        parts.append(block("Notes", notes, "", show_time=True))
    foot = f"Built from the night log. Updated {esc(hhmm(updated))}." + (f" Log lines skipped: {skipped}." if skipped else "")
    return ("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Done overnight</title>"
            "<link rel=\"stylesheet\" href=\"https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@500&family=IBM+Plex+Sans:wght@400;600&display=swap\">"
            f"<style>{CSS}</style></head><body><main><header><h1>Done overnight</h1>"
            "<p class=\"sub\">Night watch. Each change says how to undo it.</p></header>"
            f"{strip}{''.join(parts)}<footer>{foot}</footer></main></body></html>\n")


def main(argv: list[str]) -> int:
    log = Path(argv[1]) if len(argv) > 1 else LOG
    out = Path(argv[2]) if len(argv) > 2 else OUT
    rows, skipped = read_rows(log)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(rows, skipped), encoding="utf-8")
    print(f"night page: {out} · {len(rows)} rows · done {sum(r['kind'] == 'done' for r in rows)} · skipped {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
