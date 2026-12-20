"""Build the self-contained visualizer HTML (design section 5). No AI is called.

The page embeds one JSON document produced here. Every map item links down to
facts and source lines; KnownInfos without facts are marked "untraced", and
facts that failed `kb check` are shown with their problems, never hidden.
"""

import json
from pathlib import Path

from . import space as space_mod
from .store import DATA_DIR, REPO_ROOT

TEMPLATE = Path(__file__).resolve().parent / "assets" / "view.html"
PLACEHOLDER = "__APPLAUD_VIEW_DATA__"
FORMAT = "applaud-view/1"
CONTEXT_LINES = 3


class OutputError(RuntimeError):
    pass


def guard_output(path, allow_repo_home=False):
    """Never write personal data into tracked repository files.

    build/ is ignored by git, so it is allowed for sample renders.
    """
    path = Path(path).resolve()
    inside = path == REPO_ROOT or REPO_ROOT in path.parents
    if inside and not allow_repo_home and (REPO_ROOT / "build") not in path.parents:
        raise OutputError(f"{path} is inside the repository; write it outside, or under build/.")


def _fact_issues(store):
    by_file = {}
    prefix = f"{DATA_DIR}/facts/"
    for issue in store.issues:
        if issue.where.startswith(prefix) and issue.where.endswith(".json"):
            fact_id = issue.where[len(prefix):-len(".json")]
            by_file.setdefault(fact_id, []).append({"level": issue.level, "message": issue.message})
    return by_file


def _context(store, fact):
    source = store.sources.get(fact.get("source"))
    lines = fact.get("lines")
    if source is None or not isinstance(lines, list) or len(lines) != 2:
        return None
    first, last = lines
    if not (isinstance(first, int) and isinstance(last, int) and 1 <= first <= last <= len(source.lines)):
        return None
    start = max(1, first - CONTEXT_LINES)
    end = min(len(source.lines), last + CONTEXT_LINES)
    return {"start": start, "lines": source.lines[start - 1:end]}


def _latest_answers(store):
    """The answer.md of the newest successful run per purpose (shown in the 個性 tab)."""
    out = {}
    runs = store.data / "runs"
    if not runs.is_dir():
        return out
    for run_dir in sorted(runs.iterdir(), reverse=True):
        record_path, answer = run_dir / "run.json", run_dir / "answer.md"
        if not (record_path.is_file() and answer.is_file()):
            continue
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        purpose = record.get("purpose")
        if record.get("status") == "ok" and purpose and purpose not in out:
            out[purpose] = {"run": run_dir.name, "mode": record.get("mode", "read"),
                            "text": answer.read_text(encoding="utf-8")}
    return out


def build_data(store):
    lower = {name.lower(): name for name in store.terms}
    fact_issues = _fact_issues(store)
    terms = []
    for term in sorted(store.terms.values(), key=lambda t: (t.purpose, t.name.lower())):
        relations = []
        for r in term.relations:
            target = r["Term"]
            if target in store.terms:
                resolved, match = target, "exact"
            elif target.lower() in lower:
                resolved, match = lower[target.lower()], "case"
            else:
                resolved, match = None, "missing"
            relations.append({"term": target, "target": resolved, "match": match,
                              "reason": r["RelationReason"], "factIds": r.get("FactIDs", []) or []})
        terms.append({
            "name": term.name, "label": term.label, "kind": term.kind, "purpose": term.purpose,
            "subjects": term.subjects, "legacy": term.legacy, "file": term.file,
            "known": [{
                "id": k.id, "text": k.text, "point": k.point, "traced": k.traced,
                "factIds": k.fact_ids, "documentIds": k.document_ids,
                "firstRun": k.first_run, "updatedRun": k.updated_run,
            } for k in term.known],
            "unknowns": term.unknowns, "resolved": term.resolved, "relations": relations,
        })
    facts = {}
    for fact_id, fact in sorted(store.facts.items()):
        problems = fact_issues.get(fact_id, [])
        facts[fact_id] = {
            "id": fact_id, "source": fact["source"], "lines": fact.get("lines"),
            "quote": fact["quote"], "speaker": fact["speaker"], "kind": fact["kind"],
            "claim": fact["claim"], "run": fact.get("run", ""),
            "status": "error" if any(p["level"] == "error" for p in problems) else "ok",
            "problems": problems, "context": _context(store, fact),
        }
    sources = {sid: {"label": s.metadata.get("label", ""), "title": s.metadata.get("title", ""),
                     "url": s.metadata.get("url", ""), "lines": len(s.lines)}
               for sid, s in sorted(store.sources.items())}
    purposes = [{"name": name, "question": store.purposes.get(name, {}).get("question", "")}
                for name in store.all_purposes()]
    known = [k for t in store.terms.values() for k in t.known]
    return {
        "format": FORMAT,
        "home": store.home.name,
        "purposes": purposes,
        "terms": terms,
        "facts": facts,
        "sources": sources,
        "issues": [vars(i) for i in store.issues],
        "space": space_mod.build(store),
        "answers": _latest_answers(store),
        "summary": {
            "terms": len(store.terms), "known": len(known),
            "traced": sum(k.traced for k in known), "facts": len(store.facts),
            "unknowns": sum(len(t.unknowns) for t in store.terms.values()),
            "errors": len(store.errors), "warnings": len(store.warnings),
        },
    }


def render(store):
    data = json.dumps(build_data(store), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    # Keep the JSON from closing the <script> element or starting a comment.
    data = data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    template = TEMPLATE.read_text(encoding="utf-8")
    if template.count(PLACEHOLDER) != 1:
        raise RuntimeError("view template must contain the data placeholder exactly once")
    return template.replace(PLACEHOLDER, data)
