"""Load an Applaud home directory and validate everything in it.

Layout (docs/design/agent-knowledge-store.md, section 2.1):

    <home>/inputs.yaml                         optional
    <home>/purposes/<name>.yaml                optional
    <home>/applaud_data/documents/document.list
    <home>/applaud_data/documents/source_metadata.json   optional
    <home>/applaud_data/documents/dbs/<id>
    <home>/applaud_data/reflections_data/data_model/<Term>.json
    <home>/applaud_data/facts/<id>.json        optional
    <home>/applaud_data/people.json            optional
    <home>/applaud_data/state/<purpose>.json   optional

Files written in 2023 (no Kind, Purpose, ID or FactIDs) load as legacy data:
their KnownInfos are "untraced" (no evidence checked yet), not errors.
"""

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = "applaud_data"
DEFAULT_HOME = "~/applaud-home"
LEGACY_PURPOSE = "praise"
UNCLASSIFIED = "unclassified"
DEFAULT_KINDS = ("trait", "person", "method", "output", "concept")
FACT_KINDS = ("self", "reaction")
LABEL_MAX = 40


@dataclass
class Issue:
    level: str          # "error" or "warning"
    code: str
    where: str
    message: str


@dataclass
class Source:
    id: str
    lines: list
    metadata: dict


@dataclass
class Known:
    id: str
    text: str
    point: float
    document_ids: list
    fact_ids: list
    legacy_id: bool
    first_run: str = ""
    updated_run: str = ""

    @property
    def traced(self):
        return bool(self.fact_ids)


@dataclass
class Term:
    name: str
    file: str
    kind: str
    purpose: str
    subjects: list
    known: list
    unknowns: list
    resolved: list
    relations: list
    legacy: bool
    label: str = ""          # one phrase for the person, e.g. 「〜を大切にする人」


@dataclass
class Store:
    home: Path
    sources: dict = field(default_factory=dict)
    terms: dict = field(default_factory=dict)
    facts: dict = field(default_factory=dict)
    aliases: dict = field(default_factory=dict)
    state: dict = field(default_factory=dict)
    inputs: list = field(default_factory=list)
    purposes: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)

    @property
    def data(self):
        return self.home / DATA_DIR

    def error(self, code, where, message):
        self.issues.append(Issue("error", code, where, message))

    def warn(self, code, where, message):
        self.issues.append(Issue("warning", code, where, message))

    @property
    def errors(self):
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self):
        return [i for i in self.issues if i.level == "warning"]

    def rel(self, path):
        try:
            return str(Path(path).relative_to(self.home))
        except ValueError:
            return str(path)

    def known_by_id(self):
        return {k.id: (t, k) for t in self.terms.values() for k in t.known}

    def canonical(self, person):
        return self.aliases.get(person, person)

    def all_purposes(self):
        names = {t.purpose for t in self.terms.values()} | set(self.purposes)
        return sorted(names)


class HomeError(RuntimeError):
    pass


def resolve_home(arg=None):
    raw = arg or os.environ.get("APPLAUD_HOME") or DEFAULT_HOME
    return Path(raw).expanduser().resolve()


def inside_repo(home):
    home = Path(home).resolve()
    return home == REPO_ROOT or REPO_ROOT in home.parents


def guard_writable(home, allow_repo_home=False):
    """Operational data must never live inside the repository (design 2.1)."""
    if inside_repo(home) and not allow_repo_home:
        raise HomeError(
            f"APPLAUD_HOME {home} is inside the repository {REPO_ROOT}; "
            "operational data must stay outside it so it is never committed."
        )


# ---------------------------------------------------------------- helpers

def _read_json(store, path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        store.error("not-utf8", store.rel(path), "file is not UTF-8")
    except json.JSONDecodeError as e:
        store.error("bad-json", store.rel(path), f"invalid JSON: {e}")
    return None


def _read_yaml(store, path):
    try:
        return yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        store.error("not-utf8", store.rel(path), "file is not UTF-8")
    except yaml.YAMLError as e:
        store.error("bad-yaml", store.rel(path), f"invalid YAML: {e}")
    return None


def _is_str(v):
    return isinstance(v, str) and v != ""


def _str_list(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _point(store, where, raw):
    """Point is 0-100. 2023 prompts asked for "<Point>", so numeric strings exist."""
    value = raw
    if isinstance(raw, str):
        try:
            value = float(raw)
        except ValueError:
            store.error("bad-point", where, f"Point {raw!r} is not a number")
            return 0.0
        store.warn("point-is-string", where, f"Point {raw!r} is a string; store it as a number")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        store.error("bad-point", where, f"Point {raw!r} is not a number")
        return 0.0
    if not 0 <= value <= 100:
        store.error("bad-point", where, f"Point {value} is outside 0-100")
    return float(value)


# ---------------------------------------------------------------- loading

def _load_sources(store):
    documents = store.data / "documents"
    listing = documents / "document.list"
    if not listing.is_file():
        store.error("no-document-list", store.rel(listing), "document.list is missing")
        return
    metadata = {}
    meta_path = documents / "source_metadata.json"
    if meta_path.is_file():
        metadata = _read_json(store, meta_path) or {}
        if not isinstance(metadata, dict):
            store.error("bad-metadata", store.rel(meta_path), "must be an object keyed by DocumentID")
            metadata = {}
    base = (documents / "dbs").resolve()
    for number, raw in enumerate(listing.read_text(encoding="utf-8").splitlines(), 1):
        source_id = raw.strip()
        if not source_id:
            continue
        where = f"{store.rel(listing)}:{number}"
        if source_id in store.sources:
            store.error("duplicate-source", where, f"DocumentID {source_id} is listed twice")
            continue
        path = (base / source_id).resolve()
        if not path.is_relative_to(base):
            store.error("bad-source-path", where, f"DocumentID {source_id} points outside dbs/")
            continue
        if not path.is_file():
            store.error("missing-source", where, f"dbs/{source_id} does not exist")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            store.error("not-utf8", store.rel(path), "source is not UTF-8; it was not loaded")
            continue
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        meta = metadata.get(source_id, {})
        if not isinstance(meta, dict):
            store.error("bad-metadata", store.rel(meta_path), f"entry {source_id} must be an object")
            meta = {}
        pattern = meta.get("speakerPattern")
        if pattern is not None:
            try:
                if "speaker" not in re.compile(pattern).groupindex:
                    store.error("bad-speaker-pattern", store.rel(meta_path),
                                f"{source_id}: speakerPattern needs a (?P<speaker>...) group")
            except re.error as e:
                store.error("bad-speaker-pattern", store.rel(meta_path), f"{source_id}: {e}")
        store.sources[source_id] = Source(source_id, lines, meta)
    for source_id in metadata:
        if source_id not in store.sources:
            store.warn("orphan-metadata", store.rel(meta_path),
                       f"{source_id} has metadata but is not in document.list")


def _load_people(store):
    path = store.data / "people.json"
    if not path.is_file():
        return
    data = _read_json(store, path)
    people = data.get("people") if isinstance(data, dict) else None
    if not isinstance(people, list):
        store.error("bad-people", store.rel(path), 'expected {"people": [...]}')
        return
    for entry in people:
        if not isinstance(entry, dict) or not _is_str(entry.get("id")):
            store.error("bad-people", store.rel(path), "each person needs an id")
            continue
        names = [entry["id"], *entry.get("aliases", [])]
        for name in names:
            if not _is_str(name):
                store.error("bad-people", store.rel(path), f"{entry['id']}: aliases must be strings")
                continue
            if name in store.aliases and store.aliases[name] != entry["id"]:
                store.error("alias-conflict", store.rel(path), f"{name} belongs to two people")
            store.aliases[name] = entry["id"]


def _load_facts(store):
    directory = store.data / "facts"
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.json")):
        where = store.rel(path)
        fact = _read_json(store, path)
        if fact is None:
            continue
        if not isinstance(fact, dict):
            store.error("bad-fact", where, "a fact must be a JSON object")
            continue
        missing = [k for k in ("id", "source", "quote", "speaker", "kind", "claim") if not _is_str(fact.get(k))]
        if missing:
            store.error("bad-fact", where, f"missing text fields: {', '.join(missing)}")
            continue
        if fact["id"] != path.stem:
            store.error("fact-id-file", where, f"id {fact['id']} differs from the file name")
        if fact["id"] in store.facts:
            store.error("duplicate-fact", where, f"fact {fact['id']} appears twice")
            continue
        if fact["kind"] not in FACT_KINDS:
            store.error("bad-fact-kind", where, f"kind must be one of {FACT_KINDS}")
        store.facts[fact["id"]] = fact
        _check_fact_against_source(store, where, fact)


def _check_fact_against_source(store, where, fact):
    source = store.sources.get(fact["source"])
    if source is None:
        store.error("unknown-source", where, f"source {fact['source']} is not in document.list")
        return
    lines = fact.get("lines")
    if (not isinstance(lines, list) or len(lines) != 2
            or not all(isinstance(n, int) and not isinstance(n, bool) for n in lines)):
        store.error("bad-lines", where, "lines must be [first, last] line numbers")
        return
    first, last = lines
    if not 1 <= first <= last <= len(source.lines):
        store.error("lines-out-of-range", where,
                    f"lines {first}-{last} outside {fact['source']} (1-{len(source.lines)})")
        return
    excerpt = "\n".join(source.lines[first - 1:last])
    if fact["quote"] not in excerpt:
        store.error("quote-not-found", where,
                    f"quote is not a literal substring of {fact['source']} lines {first}-{last}")
    expected = _speaker_of(store, source, source.lines[first - 1])
    if expected is None:
        store.warn("speaker-unverified", where,
                   f"{fact['source']} has no author or speakerPattern; speaker not checked")
    elif store.canonical(expected) != store.canonical(fact["speaker"]):
        store.error("speaker-mismatch", where,
                    f"speaker {fact['speaker']} but line {first} is by {expected}")


def _speaker_of(store, source, line):
    pattern = source.metadata.get("speakerPattern")
    if pattern:
        try:
            match = re.search(pattern, line)
        except re.error:
            return None
        if match and match.groupdict().get("speaker"):
            return match.group("speaker").strip()
    author = source.metadata.get("author")
    return author if _is_str(author) else None


def _load_terms(store):
    directory = store.data / "reflections_data" / "data_model"
    if not directory.is_dir():
        store.error("no-reflections", store.rel(directory), "reflections_data/data_model is missing")
        return
    allowed_kinds = set(DEFAULT_KINDS)
    for purpose in store.purposes.values():
        allowed_kinds.update(purpose.get("terms", {}).get("kinds", []))
    for path in sorted(directory.glob("*.json")):
        term = _parse_term(store, path, allowed_kinds)
        if term is None:
            continue
        if term.name in store.terms:
            store.error("duplicate-term", store.rel(path),
                        f"Term {term.name} also defined in {store.terms[term.name].file}")
            continue
        store.terms[term.name] = term


def _parse_term(store, path, allowed_kinds):
    where = store.rel(path)
    raw = _read_json(store, path)
    if raw is None:
        return None
    contents = raw.get("contents") if isinstance(raw, dict) else None
    if not isinstance(contents, dict) or not _is_str(contents.get("Term")):
        store.error("bad-term", where, 'expected {"name": ..., "contents": {"Term": ...}}')
        return None
    name = contents["Term"]
    if raw.get("name") != name:
        store.warn("name-mismatch", where, f"name {raw.get('name')!r} differs from Term {name!r}")
    legacy = "Purpose" not in contents
    kind = contents.get("Kind", UNCLASSIFIED)
    if kind != UNCLASSIFIED and kind not in allowed_kinds:
        store.error("bad-kind", where, f"Kind {kind!r} is not one of {sorted(allowed_kinds)}")
    purpose = contents.get("Purpose", LEGACY_PURPOSE)
    if not _is_str(purpose):
        store.error("bad-purpose", where, "Purpose must be a name")
        purpose = LEGACY_PURPOSE
    subjects = contents.get("Subjects", [])
    if not _str_list(subjects):
        store.error("bad-subjects", where, "Subjects must be a list of names")
        subjects = []
    label = contents.get("Label", "")
    if not isinstance(label, str):
        store.error("bad-label", where, "Label must be one phrase (a string)")
        label = ""
    label = label.strip()
    if len(label) > LABEL_MAX:
        store.warn("label-long", where, f"Label has {len(label)} characters; keep it to one phrase (<= {LABEL_MAX})")

    known = []
    infos = contents.get("KnownInfos", [])
    if not isinstance(infos, list):
        store.error("bad-knowninfos", where, "KnownInfos must be a list")
        infos = []
    for index, info in enumerate(infos, 1):
        item = f"{where} KnownInfos[{index}]"
        if not isinstance(info, dict) or not _is_str(info.get("KnownInfo")):
            store.error("bad-knowninfo", item, "each KnownInfo needs text")
            continue
        document_ids = info.get("DocumentIDs", [])
        if not _str_list(document_ids):
            store.error("bad-document-ids", item, "DocumentIDs must be a list of IDs")
            document_ids = []
        for doc in document_ids:
            if doc not in store.sources:
                store.error("unknown-document", item, f"DocumentID {doc} is not in document.list")
        fact_ids = info.get("FactIDs", [])
        if not _str_list(fact_ids):
            store.error("bad-fact-ids", item, "FactIDs must be a list of IDs")
            fact_ids = []
        explicit = info.get("ID")
        if explicit is not None and not _is_str(explicit):
            store.error("bad-known-id", item, "ID must be text")
            explicit = None
        history = info.get("History", [])
        if not isinstance(history, list) or not all(
            isinstance(h, dict) and _is_str(h.get("KnownInfo")) and _is_str(h.get("Run")) for h in history
        ):
            store.error("bad-history", item, "History entries need KnownInfo and Run")
        known.append(Known(
            id=explicit or f"{name}#{index}",
            text=info["KnownInfo"],
            point=_point(store, item, info.get("Point", 0)),
            document_ids=document_ids,
            fact_ids=fact_ids,
            legacy_id=explicit is None,
            first_run=info.get("FirstRun", "") if isinstance(info.get("FirstRun", ""), str) else "",
            updated_run=info.get("UpdatedRun", "") if isinstance(info.get("UpdatedRun", ""), str) else "",
        ))

    unknowns = contents.get("UnknownInfo", [])
    if not _str_list(unknowns):
        store.error("bad-unknowninfo", where, "UnknownInfo must be a list of text")
        unknowns = []
    resolved = contents.get("ResolvedUnknowns", [])
    if not isinstance(resolved, list) or not all(
        isinstance(r, dict) and _is_str(r.get("UnknownInfo")) and _is_str(r.get("ByKnownInfo")) for r in resolved
    ):
        store.error("bad-resolved", where, "ResolvedUnknowns entries need UnknownInfo and ByKnownInfo")
        resolved = []
    relations = contents.get("Relations", [])
    if not isinstance(relations, list) or not all(
        isinstance(r, dict) and _is_str(r.get("Term")) and isinstance(r.get("RelationReason"), str)
        for r in relations
    ):
        store.error("bad-relations", where, "Relations entries need Term and RelationReason")
        relations = []
    term = Term(name, where, kind, purpose, subjects, known, unknowns, resolved, relations, legacy, label)
    if kind == "trait" and not legacy and not label:
        store.warn("label-missing", where, "a trait needs a Label: one phrase such as 「〜の人」「〜の傾向がある」「〜を大切にする人」")
    return term


def _load_inputs(store):
    path = store.home / "inputs.yaml"
    if not path.is_file():
        return
    data = _read_yaml(store, path)
    inputs = data.get("inputs") if isinstance(data, dict) else None
    if not isinstance(inputs, list):
        store.error("bad-inputs", store.rel(path), "expected inputs: [...]")
        return
    seen = set()
    for number, entry in enumerate(inputs, 1):
        item = f"{store.rel(path)} inputs[{number}]"
        if not isinstance(entry, dict) or not _is_str(entry.get("id")):
            store.error("bad-input", item, "each input needs an id")
            continue
        if entry["id"] in seen:
            store.error("duplicate-input", item, f"input {entry['id']} appears twice")
        seen.add(entry["id"])
        if not _str_list(entry.get("files")) or not entry["files"]:
            store.error("bad-input", item, "files must be a non-empty list of paths or globs")
        pattern = entry.get("speaker_pattern")
        if pattern is not None:
            try:
                if "speaker" not in re.compile(pattern).groupindex:
                    store.error("bad-speaker-pattern", item, "speaker_pattern needs a (?P<speaker>...) group")
            except re.error as e:
                store.error("bad-speaker-pattern", item, str(e))
        store.inputs.append(entry)


def _load_purposes(store):
    directory = store.home / "purposes"
    if not directory.is_dir():
        return
    input_ids = {entry["id"] for entry in store.inputs}
    for path in sorted(directory.glob("*.yaml")):
        where = store.rel(path)
        data = _read_yaml(store, path)
        if not isinstance(data, dict):
            store.error("bad-purpose", where, "a purpose must be a YAML mapping")
            continue
        if data.get("name") != path.stem:
            store.error("bad-purpose", where, f"name must equal the file name ({path.stem})")
            continue
        if not _is_str(data.get("question")):
            store.error("bad-purpose", where, "question is required")
        terms = data.get("terms")
        if not isinstance(terms, dict) or not _str_list(terms.get("kinds")) or not terms["kinds"]:
            store.error("bad-purpose", where, "terms.kinds must list the Term kinds this purpose creates")
            data["terms"] = {"kinds": []}
        for input_id in data.get("inputs", []) or []:
            if store.inputs and input_id not in input_ids:
                store.error("unknown-input", where, f"input {input_id} is not in inputs.yaml")
        store.purposes[data["name"]] = data


def _load_state(store):
    directory = store.data / "state"
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.json")):
        data = _read_json(store, path)
        sources = data.get("sources") if isinstance(data, dict) else None
        if not isinstance(sources, dict):
            store.error("bad-state", store.rel(path), 'expected {"sources": {id: {"lines_read": n}}}')
            continue
        read = {}
        for source_id, entry in sources.items():
            n = entry.get("lines_read") if isinstance(entry, dict) else None
            if not isinstance(n, int) or isinstance(n, bool) or n < 0:
                store.error("bad-state", store.rel(path), f"{source_id}: lines_read must be >= 0")
                continue
            if source_id not in store.sources:
                store.warn("state-unknown-source", store.rel(path), f"{source_id} is not in document.list")
            read[source_id] = n
        store.state[path.stem] = read


# ---------------------------------------------------------------- cross checks

def _cross_check(store):
    known_ids = {}
    for term in store.terms.values():
        for k in term.known:
            if k.id in known_ids:
                store.error("duplicate-known-id", term.file, f"KnownInfo ID {k.id} also in {known_ids[k.id]}")
            known_ids[k.id] = term.file
    lower = {name.lower(): name for name in store.terms}
    for term in store.terms.values():
        for k in term.known:
            for fact_id in k.fact_ids:
                if fact_id not in store.facts:
                    store.error("unknown-fact", term.file, f"{k.id}: fact {fact_id} does not exist")
            _check_point_rubric(store, term, k)
            fact_sources = {store.facts[f]["source"] for f in k.fact_ids if f in store.facts}
            for doc in sorted(fact_sources - set(k.document_ids)):
                store.warn("document-ids-incomplete", term.file,
                           f"{k.id}: DocumentIDs lacks {doc}, used by its facts")
        for r in term.resolved:
            if r["ByKnownInfo"] not in known_ids:
                store.error("unknown-known-id", term.file,
                            f"ResolvedUnknowns refers to missing KnownInfo {r['ByKnownInfo']}")
        for relation in term.relations:
            target = relation["Term"]
            if target in store.terms:
                pass
            elif target.lower() in lower:
                store.warn("relation-case", term.file,
                           f"relation to {target!r} matches {lower[target.lower()]!r} only by case")
            else:
                store.warn("relation-missing", term.file, f"relation to unknown Term {target!r}")
            for fact_id in relation.get("FactIDs", []) or []:
                if fact_id not in store.facts:
                    store.error("unknown-fact", term.file, f"relation to {target}: fact {fact_id} does not exist")


def _check_point_rubric(store, term, known):
    """Design 2.5: Point is confidence, bounded by how much evidence supports it."""
    if not known.traced:
        return
    facts = [store.facts[f] for f in known.fact_ids if f in store.facts]
    scenes = {(f["source"], tuple(f.get("lines", []))) for f in facts if f["kind"] == "self"}
    reactions = [f for f in facts if f["kind"] == "reaction"]
    if known.point >= 80 and (len(scenes) < 3 or not reactions):
        need = "3 self facts from different places and a reaction"
    elif known.point >= 50 and len(scenes) < 2:
        need = "2 self facts"
    elif known.point >= 20 and not facts:
        need = "a fact"
    else:
        return
    store.warn("point-rubric", term.file, f"{known.id}: Point {known.point:g} needs {need}")


def load(home):
    store = Store(home=Path(home).resolve())
    if not store.data.is_dir():
        store.error("no-data", store.rel(store.data), f"{DATA_DIR}/ is missing under {store.home}")
        return store
    _load_inputs(store)
    _load_purposes(store)
    _load_sources(store)
    _load_people(store)
    _load_facts(store)
    _load_terms(store)
    _load_state(store)
    _cross_check(store)
    return store
