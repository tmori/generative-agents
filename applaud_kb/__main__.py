"""kb: check and index an Applaud home. No AI is called.

    python3 -m applaud_kb check [--home DIR] [--json]
    python3 -m applaud_kb index [--home DIR] [--stdout] [--allow-repo-home]
    python3 -m applaud_kb view  [--home DIR] [--output FILE]

DIR defaults to $APPLAUD_HOME, then ~/applaud-home.
"""

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

from . import index as index_mod
from . import view as view_mod
from .store import HomeError, guard_writable, load, resolve_home
from .view import OutputError, guard_output


def _summary(store):
    known = [k for t in store.terms.values() for k in t.known]
    kinds = Counter(t.kind for t in store.terms.values())
    return {
        "home": str(store.home),
        "sources": len(store.sources),
        "terms": len(store.terms),
        "terms_by_kind": dict(sorted(kinds.items())),
        "legacy_terms": sum(t.legacy for t in store.terms.values()),
        "known_infos": len(known),
        "traced": sum(k.traced for k in known),
        "untraced": sum(not k.traced for k in known),
        "facts": len(store.facts),
        "unknowns": sum(len(t.unknowns) for t in store.terms.values()),
        "purposes": store.all_purposes(),
        "errors": len(store.errors),
        "warnings": len(store.warnings),
    }


def cmd_check(args):
    store = load(resolve_home(args.home))
    summary = _summary(store)
    if args.json:
        issues = [vars(i) for i in store.issues]
        print(json.dumps({"summary": summary, "issues": issues}, ensure_ascii=False, indent=2))
    else:
        for issue in store.issues:
            print(f"{issue.level.upper():7} {issue.code:24} {issue.where}: {issue.message}")
        s = summary
        print(f"home {s['home']}")
        print(f"sources {s['sources']}, terms {s['terms']} (legacy {s['legacy_terms']}), "
              f"facts {s['facts']}, unknowns {s['unknowns']}")
        print(f"KnownInfos {s['known_infos']}: traced {s['traced']}, untraced {s['untraced']}")
        print(f"kinds {s['terms_by_kind']}, purposes {s['purposes']}")
        print(f"errors {s['errors']}, warnings {s['warnings']}")
    return 1 if store.errors else 0


def cmd_index(args):
    home = resolve_home(args.home)
    store = load(home)
    if store.errors:
        for issue in store.errors:
            print(f"ERROR   {issue.code:24} {issue.where}: {issue.message}", file=sys.stderr)
        print("index not written: fix the errors first (kb check)", file=sys.stderr)
        return 1
    text = index_mod.build(store)
    if index_mod.over_budget(text):
        print(f"WARNING INDEX.md is {len(text)} characters, over the budget of "
              f"{index_mod.CHAR_BUDGET}; run a consolidation pass", file=sys.stderr)
    if args.stdout:
        sys.stdout.write(text)
        return 0
    try:
        guard_writable(home, args.allow_repo_home)
    except HomeError as e:
        print(f"ERROR   {e}", file=sys.stderr)
        return 2
    path = store.data / "INDEX.md"
    path.write_text(text, encoding="utf-8")
    print(f"wrote {path} ({len(text)} characters)")
    return 0


def cmd_view(args):
    home = resolve_home(args.home)
    store = load(home)
    output = Path(args.output).expanduser() if args.output else home / "applaud.html"
    try:
        guard_output(output, args.allow_repo_home)
    except OutputError as e:
        print(f"ERROR   {e}", file=sys.stderr)
        return 2
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(view_mod.render(store), encoding="utf-8")
    print(f"wrote {output.resolve()}")
    print(f"terms {len(store.terms)}, facts {len(store.facts)}, "
          f"errors {len(store.errors)}, warnings {len(store.warnings)} (shown in the page)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kb", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="validate everything in the home; exit 1 on errors")
    check.add_argument("--home")
    check.add_argument("--json", action="store_true")
    check.set_defaults(func=cmd_check)
    idx = sub.add_parser("index", help="regenerate applaud_data/INDEX.md from the JSON files")
    idx.add_argument("--home")
    idx.add_argument("--stdout", action="store_true", help="print instead of writing")
    idx.add_argument("--allow-repo-home", action="store_true",
                     help="allow writing inside the repository (sample data only)")
    idx.set_defaults(func=cmd_index)
    vw = sub.add_parser("view", help="write the visualizer HTML (default $APPLAUD_HOME/applaud.html)")
    vw.add_argument("--home")
    vw.add_argument("--output", help="HTML path; inside the repository only under build/")
    vw.add_argument("--allow-repo-home", action="store_true",
                    help="allow writing anywhere inside the repository (sample data only)")
    vw.set_defaults(func=cmd_view)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
