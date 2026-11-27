"""Non-interactive command-line interface for AssetLens."""

import argparse
from contextlib import closing
import json
import sqlite3
import sys

from . import query, store


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)

    def print_help(self, file=None):
        if self.json_help:
            print(json.dumps({"help": self.format_help()}), file=file)
        else:
            super().print_help(file)


def build_parser(json_help=False):
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--db", metavar="PATH", help="SQLite index path")
    common.add_argument("--json", action="store_true", help="write one JSON object")
    common.add_argument("--project", metavar="NAME", help="select a registered project")
    root = Parser(prog="assetlens", parents=[common], allow_abbrev=False)
    root.json_help = json_help

    def add(parent, name, **kwargs):
        child = parent.add_parser(name, parents=[common], allow_abbrev=False, **kwargs)
        child.json_help = json_help
        return child

    def page(parser, size="--limit", default=100):
        parser.add_argument(size, type=int, default=default)
        parser.add_argument("--offset", type=int, default=0)

    commands = root.add_subparsers(dest="command", required=True)
    projects = add(commands, "projects").add_subparsers(dest="action", required=True)
    register = add(projects, "add")
    register.add_argument("name")
    register.add_argument("path")
    page(add(projects, "list"))

    scan = add(commands, "scan", help="refresh a project index, or all registered indices")
    scan.add_argument("target", nargs="?", metavar="PROJECT|all")

    reports = add(commands, "report").add_subparsers(dest="report", required=True)
    unused = add(reports, "unused")
    unused.add_argument("--type")
    unused.add_argument("--reason", choices=query.UNUSED_REASONS)
    unused.add_argument("--include-all", action="store_true", help="include all zero-incoming-reference categories")
    page(unused)
    page(add(reports, "duplicates"))
    page(add(reports, "largest"), "-n", 10)
    add(reports, "summary")
    search = add(commands, "search", help="search asset paths by substring or glob")
    search.add_argument("query")
    search.add_argument("--type")
    page(search)
    for name in ("refs", "deps"):
        lookup = add(commands, name)
        lookup.add_argument("asset", help="Assets-relative path or GUID")
        page(lookup)
    exports = add(commands, "export").add_subparsers(dest="format", required=True)
    add(exports, "dataset").add_argument("--out", required=True, metavar="FILE.jsonl")
    return root


def dispatch(conn, args):
    project = getattr(args, "project", None)
    if args.command == "projects":
        if args.action == "add":
            return query.add_project(conn, args.name, args.path)
        return query.list_projects(conn, args.limit, args.offset)
    if args.command == "scan":
        if project and args.target and args.target != project:
            raise ValueError("Choose one scan target using PROJECT or --project")
        if args.target == "all":
            scans = []
            offset = 0
            while offset is not None:
                batch = query.list_projects(conn, limit=100, offset=offset)
                for item in batch["items"]:
                    scans.append(query.scan_project(conn, item["name"]))
                offset = batch["next_offset"]
            return {"count": len(scans), "items": scans}
        return query.scan_project(conn, args.target or query.resolve_project(conn, project))
    project = query.resolve_project(conn, project)
    if args.command == "search":
        return query.search_assets(conn, project, args.query, args.type, args.limit, args.offset)
    if args.command == "report":
        if args.report == "unused":
            return query.find_unused(
                conn, project, args.type, args.limit, args.offset, reason=args.reason, include_all=args.include_all,
            )
        if args.report == "duplicates":
            return query.find_duplicates(conn, project, args.limit, args.offset)
        if args.report == "largest":
            return query.largest_assets(conn, project, args.n, args.offset)
        return query.asset_summary(conn, project)
    if args.command == "refs":
        return query.who_references(conn, project, args.asset, args.limit, args.offset)
    if args.command == "deps":
        return query.deps(conn, project, args.asset, args.limit, args.offset)
    return query.export_dataset(conn, project, args.out)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    machine = "--json" in argv
    try:
        args = build_parser(json_help=machine).parse_args(argv)
        with closing(store.connect(getattr(args, "db", None))) as conn:
            result = dispatch(conn, args)
        code = 0
    except store.NotFound as exc:
        result, code = {"error": str(exc)}, 2
    except (ValueError, OSError, sqlite3.Error, OverflowError) as exc:
        result, code = {"error": str(exc)}, 1

    if machine:
        print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    elif code:
        print(f"assetlens: {result['error']}", file=sys.stderr)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
