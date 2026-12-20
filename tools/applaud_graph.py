"""Build a self-contained reflection graph from an Applaud run or saved JSON."""

import argparse
from datetime import date
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent_backend import AGENT_PROVIDERS, AgentError, request

TEMPLATE = ROOT / "tools" / "applaud_assets" / "reflection.html"
FORMAT = "applaud-reflections/1"


def object_schema(**properties):
    return {
        "type": "object", "properties": properties,
        "required": list(properties), "additionalProperties": False,
    }


def array_schema(items):
    return {"type": "array", "items": items}


STRING = {"type": "string"}
GRAPH_SCHEMA = object_schema(
    title=STRING, description=STRING,
    facts=array_schema(object_schema(
        id=STRING, label=STRING, claim=STRING, sourceId=STRING, quote=STRING,
    )),
    reflections=array_schema(object_schema(
        id=STRING, label=STRING, title=STRING, summary=STRING, caveat=STRING,
        evidence=array_schema(object_schema(factId=STRING, reason=STRING)),
    )),
    relations=array_schema(object_schema(**{
        "from": STRING, "to": STRING, "reason": STRING, "label": STRING,
    })),
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_sources(directory):
    """Load the original document.list and text corpus, preserving DocumentIDs."""
    base = (directory / "dbs").resolve()
    metadata_path = directory / "source_metadata.json"
    metadata = read_json(metadata_path) if metadata_path.is_file() else {}
    sources = []
    seen = set()
    for source_id in (directory / "document.list").read_text(encoding="utf-8").splitlines():
        source_id = source_id.strip()
        if not source_id:
            continue
        if source_id in seen:
            raise ValueError(f"Duplicate DocumentID: {source_id}")
        seen.add(source_id)
        path = (base / source_id).resolve()
        if not path.is_relative_to(base) or not path.is_file():
            raise ValueError(f"Invalid or missing document: {source_id}")
        details = metadata.get(source_id, {})
        if not isinstance(details, dict):
            raise ValueError(f"Invalid source metadata: {source_id}")
        source = {
            key: details[key] for key in ("url", "archiveUrl", "kind", "date", "coverage")
            if isinstance(details.get(key), str)
        }
        source.update({
            "id": source_id, "label": details.get("label", source_id),
            "title": details.get("title", source_id),
            "text": path.read_text(encoding="utf-8"),
        })
        sources.append(source)
    if not sources:
        raise ValueError("The document list is empty.")
    return sources


def validate_dataset(data):
    """Validate all graph references. Return evidence IDs whose quotes are absent."""
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError(f"Expected format {FORMAT}.")
    for key in ("title", "subject", "date"):
        if not isinstance(data.get(key), str):
            raise ValueError(f"Missing text field: {key}")
    groups = {}
    ids = set()
    for key, fields in (
        ("sources", ("id", "label", "title", "text")),
        ("facts", ("id", "label", "claim", "sourceId", "quote")),
        ("reflections", ("id", "label", "title", "summary")),
    ):
        entries = data.get(key)
        if not isinstance(entries, list):
            raise ValueError(f"Expected an array: {key}")
        groups[key] = {}
        for entry in entries:
            if not isinstance(entry, dict) or not all(
                isinstance(entry.get(field), str) and entry[field] for field in fields
            ):
                raise ValueError(f"Missing required fields in {key}: {fields}")
            identifier = entry["id"]
            if identifier in ids:
                raise ValueError(f"Duplicate graph ID: {identifier}")
            ids.add(identifier)
            groups[key][identifier] = entry
    sources, facts, reflections = (groups[k] for k in ("sources", "facts", "reflections"))
    if not sources or not reflections:
        raise ValueError("At least one source and reflection are required.")
    missing = []
    for fact in facts.values():
        if fact["sourceId"] not in sources:
            raise ValueError(f"Unknown source: {fact['sourceId']}")
        if fact["quote"] not in sources[fact["sourceId"]]["text"]:
            missing.append(fact["id"])
    for reflection in reflections.values():
        links = reflection.get("evidence")
        if not isinstance(links, list):
            raise ValueError(f"Invalid evidence array: {reflection['id']}")
        for link in links:
            if (not isinstance(link, dict) or not isinstance(link.get("factId"), str)
                    or link["factId"] not in facts
                    or not isinstance(link.get("reason"), str) or not link["reason"]):
                raise ValueError(f"Invalid evidence link: {reflection['id']}")
    relations = data.get("relations")
    if not isinstance(relations, list):
        raise ValueError("Expected a relations array.")
    for link in relations:
        if (not isinstance(link, dict) or not isinstance(link.get("from"), str)
                or not isinstance(link.get("to"), str) or link["from"] not in reflections
                or link["to"] not in reflections or link["from"] == link["to"]
                or not isinstance(link.get("reason"), str) or not link["reason"]):
            raise ValueError("Invalid reflection relation.")
    return missing


def from_run(name, documents, results, provider):
    sources = load_sources(documents)
    original = read_json(results / "reflection_org.json")
    memory = read_json(results / "memory.json")
    answer = (results / "result.txt").read_text(encoding="utf-8")
    inputs = {
        "subject": name, "reflection": original, "memory": memory,
        "answer": answer, "sources": sources,
    }
    prompt = (
        "Create an evidence graph from the supplied Applaud reflection, document questions, "
        "answers, and actual source documents. Use the original reflections to produce "
        "meaningful, concise insights. Each fact must point to an existing source ID and "
        "quote a literal, contiguous substring of that source's text. Never invent a quote. "
        "Represent observed actions or statements separately from the interpretation. "
        "Use unique IDs across all facts, reflections, and source IDs. Each reflection "
        "links to fact IDs with an explanation of the relationship and states uncertainty "
        "under caveat. Relations between reflections must explain their connection without "
        "inventing causality. Write labels and descriptions in Japanese when the input is "
        "Japanese. Return only the requested JSON object; source records are added by the client.\n"
        + json.dumps(inputs, ensure_ascii=False)
    )
    graph = json.loads(request(prompt, provider=provider, schema=GRAPH_SCHEMA))
    if not isinstance(graph, dict):
        raise ValueError("The agent must return a JSON object.")
    graph.update({
        "format": FORMAT, "subject": name, "date": date.today().isoformat(),
        "sources": sources, "legacy": {
            "name": "Applaud original run", "reflection": original,
            "memory": memory, "answer": answer,
        },
    })
    validate_dataset(graph)
    return graph


def render(data, output):
    missing = validate_dataset(data)
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    template = TEMPLATE.read_text(encoding="utf-8")
    if template.count("__APPLAUD_DATA__") != 1:
        raise ValueError("The HTML template has no unique data placeholder.")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(template.replace("__APPLAUD_DATA__", encoded), encoding="utf-8")
    print(f"HTML: {output}")
    print(f"Exact quotation matches: {len(data['facts']) - len(missing)}/{len(data['facts'])}")
    if missing:
        print(f"Unmatched quotations (marked for review): {', '.join(missing)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    offline = commands.add_parser("render", help="Render validated JSON locally; calls no agent.")
    offline.add_argument("data", type=Path)
    offline.add_argument("output", type=Path)
    run = commands.add_parser("from-run", help="Use the selected agent to link a completed run to exact source quotations.")
    run.add_argument("--provider", required=True, choices=AGENT_PROVIDERS)
    run.add_argument("--name", required=True)
    run.add_argument("--documents", required=True, type=Path)
    run.add_argument("--results", required=True, type=Path)
    run.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "render":
            render(read_json(args.data), args.output)
        else:
            data = from_run(args.name, args.documents, args.results, args.provider)
            args.output_dir.mkdir(parents=True, exist_ok=True)
            path = args.output_dir / "reflection.json"
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"JSON: {path}")
            render(data, args.output_dir / "reflection.html")
    except (OSError, ValueError, AgentError) as error:
        parser.exit(1, f"Error: {error}\n")


if __name__ == "__main__":
    main()
