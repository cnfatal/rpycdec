import argparse
import json
import logging
import os
import pprint
import re
import sys
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version

from rpycdec.apk import extract_apk
from rpycdec.astdump import diff, dump_file
from rpycdec.ciphers import CIPHERS
from rpycdec.decompile import decompile
from rpycdec.persistent import (
    get_persistent,
    list_persistent,
    persistent_summary,
    set_persistent,
)
from rpycdec.rpa import create_rpa, extract_rpa, list_rpa, sealed_decryptor
from rpycdec.save import generate_new_key, get_save, list_save, save_summary, set_save
from rpycdec.state import summarize
from rpycdec.stmts import slot_order
from rpycdec.translate import TODO_MARK, extract_translations, translation_stats

logger = logging.getLogger(__name__)


def get_version() -> str:
    """The installed version, or ``unknown`` when running from a checkout.

    The version comes from the git tag through hatch-vcs, so it only exists
    once the package is built or installed.
    """
    try:
        return package_version("rpycdec")
    except PackageNotFoundError:
        return "unknown"


def regular_expression(value: str) -> str:
    """Validate a command-line regular expression."""
    try:
        re.compile(value)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"invalid regular expression: {exc}") from exc
    return value


def non_empty_suffix(value: str) -> str:
    """Validate a command-line file suffix."""
    if not value:
        raise argparse.ArgumentTypeError("suffix must not be empty")
    return value


def slot_preference(value: str) -> int:
    """Validate which rpyc slot to read first: 1/original or 2/translated."""
    try:
        return slot_order(value)[0]
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def hex_key(value: str) -> bytes:
    """Parse a hexadecimal key; its length is validated by the cipher."""
    try:
        key = bytes.fromhex(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("key must be hexadecimal") from exc
    if not key:
        raise argparse.ArgumentTypeError("key must not be empty")
    return key


def add_archive_filters(parser: argparse.ArgumentParser) -> None:
    """Add the shared path filters used by ``rpa list`` and ``rpa unpack``."""
    parser.add_argument(
        "--expression",
        "-e",
        dest="expressions",
        action="append",
        type=regular_expression,
        metavar="REGEX",
        help="match archive paths with this regular expression; may be repeated",
    )
    parser.add_argument(
        "--suffix",
        "-s",
        dest="suffixes",
        action="extend",
        nargs="+",
        type=non_empty_suffix,
        metavar="SUFFIX",
        help=(
            "match archive paths ending with any of these suffixes "
            "(case-insensitive); may be repeated"
        ),
    )


def add_state_query_args(parser: argparse.ArgumentParser, kind: str) -> None:
    """Add the shared ``FILE [EXPR]`` arguments used by the ``list`` verbs."""
    parser.add_argument("path", metavar="FILE", help=f"{kind} path")
    parser.add_argument(
        "expression",
        nargs="?",
        metavar="EXPR",
        help=(
            "JSONPath subtree to enumerate, e.g. '$.store' or '$.store.*' "
            "(default: the whole tree)"
        ),
    )
    parser.add_argument("-q", "--query", help="keep only paths containing this text")
    parser.add_argument(
        "--values", action="store_true", help="also match value summaries"
    )
    parser.add_argument(
        "--regex", action="store_true", help="treat --query as a regular expression"
    )
    parser.add_argument("--limit", type=int, help="stop after this many entries")
    parser.add_argument("--depth", type=int, help="limit recursion depth (default: 12)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")


def add_state_get_args(parser: argparse.ArgumentParser, kind: str) -> None:
    """Add the shared ``FILE EXPR`` arguments used by the ``get`` verbs."""
    parser.add_argument("path", metavar="FILE", help=f"{kind} path")
    parser.add_argument(
        "expression",
        metavar="EXPR",
        help="JSONPath of one value, e.g. '$.store.money' or '$.items[0]'",
    )
    parser.add_argument(
        "--repr",
        dest="as_repr",
        action="store_true",
        help="print the full Python repr instead of a summary",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")


def add_state_set_args(parser: argparse.ArgumentParser, kind: str) -> None:
    """Add the shared ``FILE EXPR=JSON...`` arguments used by the ``set`` verbs."""
    parser.add_argument("path", metavar="FILE", help=f"{kind} path")
    parser.add_argument(
        "assignments",
        nargs="+",
        metavar="EXPR=JSON",
        help="JSONPath=value pairs, values written as JSON",
    )
    parser.add_argument(
        "--output", "-o", help="write to another file instead of in place"
    )


def workflow(*steps: tuple[str, str]) -> str:
    """Render an ``epilog`` showing how a group's verbs compose."""
    lines = ["workflow:"]
    for number, (title, commands) in enumerate(steps, 1):
        lines.append(f"  {number}. {title}")
        for command in commands.splitlines():
            lines.append(f"       {command}")
    return "\n".join(lines)


def rpyc_decompile_files(srcs: list[str], **kwargs):
    """
    decompile rpyc file or directory.
    """
    for src in srcs:
        decompile(
            src,
            output_path=kwargs.get("output"),
            dis=kwargs.get("disassemble", False),
            prefer_slot=kwargs.get("prefer_slot"),
        )


def rpa_list_file(path: str, **kwargs):
    """
    list rpa archive contents.
    """
    with open(path, "rb") as f:
        for name, size in list_rpa(
            f,
            expressions=kwargs.get("expressions"),
            suffixes=kwargs.get("suffixes"),
        ):
            print(f"{size:>12}  {name}")


def rpa_unpack_file(path: str, **kwargs):
    """
    unpack rpa archive.
    """
    key = kwargs.get("key")
    try:
        decryptor = (
            sealed_decryptor(key, kwargs.get("cipher", "chacha20"))
            if key is not None
            else None
        )
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc

    output_path = kwargs.get("output") or os.path.dirname(path)
    try:
        with open(path, "rb") as f:
            extract_rpa(
                f,
                output_dir=output_path,
                expressions=kwargs.get("expressions"),
                suffixes=kwargs.get("suffixes"),
                raw=kwargs.get("raw", False),
                decryptor=decryptor,
                slot_key=kwargs.get("slot_key"),
                slot_cipher=kwargs.get("slot_cipher"),
            )
    except NotImplementedError as exc:
        raise SystemExit(f"error: {exc}") from exc


def rpa_pack_archive(**kwargs):
    """
    create rpa archive.
    """
    archive_format = kwargs.get("format", 3)
    key = kwargs.get("key")
    if archive_format == 3 and key is not None:
        raise SystemExit("error: --key only applies to --format 4")
    if archive_format == 4 and key is None:
        raise SystemExit("error: --format 4 requires --key")

    try:
        create_rpa(
            kwargs["output"],
            kwargs["src"],
            base_dir=kwargs.get("base"),
            archive_format=archive_format,
            key=key,
            role=kwargs.get("role", "assets"),
            release=kwargs.get("release", ""),
            cipher=kwargs.get("cipher", "chacha20"),
            slot_key=kwargs.get("slot_key"),
            slot_cipher=kwargs.get("slot_cipher"),
        )
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc


def _path_error(exc: Exception, hint: str = "") -> SystemExit:
    if isinstance(exc, KeyError):
        message = f"error: no such key {exc.args[0]!r}"
    else:
        message = f"error: {exc}"
    return SystemExit(message + (f"\n{hint}" if hint else ""))


SAVE_PATH_HINT = (
    "hint: save roots are flat dotted names, e.g. "
    "$['store.hero_money'] or $['store.event']"
)


def _print_rows(rows: list[tuple[str, str]], as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(
                [{"path": path, "value": summary} for path, summary in rows],
                indent=2,
            )
        )
        return
    for path, summary in rows:
        print(f"{path} = {summary}")


def _json_scalar(value):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return summarize(value)


def _print_value(item: str, value, as_json: bool, as_repr: bool) -> None:
    if as_json:
        print(json.dumps({"path": item, "value": _json_scalar(value)}, indent=2))
        return
    print(f"{item} = {repr(value) if as_repr else summarize(value)}")


def _list_state(path: str, info: dict, rows: list[tuple[str, str]], as_json: bool):
    if as_json:
        print(
            json.dumps(
                {
                    "file": info,
                    "entries": [
                        {"path": item, "value": summary} for item, summary in rows
                    ],
                },
                indent=2,
            )
        )
        return
    print(f"file:   {path}")
    print(f"size:   {info['size']} bytes")
    for key, label in (("signed", "signed"), ("roots", "roots"), ("class", "class")):
        if key in info:
            value = info[key]
            if key == "signed":
                value = "yes" if value else "no"
            elif key == "roots":
                value = f"{value} keys"
            print(f"{label + ':':<7} {value}")
    if "keys" in info:
        print(f"keys:   {info['keys']}")
    _print_rows(rows, False)


def save_list(**kwargs):
    """List or search a save file's roots."""
    path = kwargs["path"]
    info = save_summary(path)
    try:
        rows = list_save(
            path,
            expression=kwargs.get("expression"),
            query=kwargs.get("query"),
            include_values=kwargs.get("values", False),
            regex=kwargs.get("regex", False),
            limit=kwargs.get("limit"),
            depth=kwargs.get("depth"),
        )
    except (KeyError, ValueError) as exc:
        raise _path_error(exc, SAVE_PATH_HINT) from exc
    _list_state(path, info, rows, kwargs.get("json", False))


def save_get(**kwargs):
    """Print one value inside a save file."""
    try:
        item, value = get_save(kwargs["path"], kwargs["expression"])
    except (KeyError, ValueError) as exc:
        raise _path_error(exc, SAVE_PATH_HINT) from exc
    _print_value(item, value, kwargs.get("json", False), kwargs.get("as_repr", False))


def save_set(**kwargs):
    """Set values inside a save file."""
    path = kwargs["path"]
    key_file = kwargs.get("key")
    if save_summary(path)["signed"] and not key_file:
        print(
            "warning: save is signed; the old signature will not match",
            file=sys.stderr,
        )
    try:
        changes = set_save(
            path,
            kwargs["assignments"],
            key_file=key_file,
            output=kwargs.get("output"),
        )
    except (KeyError, ValueError) as exc:
        raise _path_error(exc, SAVE_PATH_HINT) from exc
    for item, old, new in changes:
        print(f"{item}: {old} -> {new}")


def persistent_list(**kwargs):
    """List or search a persistent file."""
    path = kwargs["path"]
    info = persistent_summary(path)
    try:
        rows = list_persistent(
            path,
            expression=kwargs.get("expression"),
            query=kwargs.get("query"),
            include_values=kwargs.get("values", False),
            regex=kwargs.get("regex", False),
            limit=kwargs.get("limit"),
            depth=kwargs.get("depth"),
        )
    except (KeyError, ValueError) as exc:
        raise _path_error(exc) from exc
    _list_state(path, info, rows, kwargs.get("json", False))


def persistent_get(**kwargs):
    """Print one value inside a persistent file."""
    try:
        item, value = get_persistent(kwargs["path"], kwargs["expression"])
    except (KeyError, ValueError) as exc:
        raise _path_error(exc) from exc
    _print_value(item, value, kwargs.get("json", False), kwargs.get("as_repr", False))


def persistent_set(**kwargs):
    """Set values inside a persistent file."""
    try:
        changes = set_persistent(
            kwargs["path"], kwargs["assignments"], output=kwargs.get("output")
        )
    except (KeyError, ValueError) as exc:
        raise _path_error(exc) from exc
    for item, old, new in changes:
        print(f"{item}: {old} -> {new}")


def rpyc_dump_ast(src: str, **kwargs):
    """
    print the canonical structure of an rpyc file, or the diff against another.
    """
    other = kwargs.get("other")
    left = dump_file(src)
    if other is None:
        pprint.pprint(left, width=110)
        return
    result = diff(left, dump_file(other), fromfile=src, tofile=other)
    print(result or f"{src} and {other} carry the same structure")


def add_translate_args(parser: argparse.ArgumentParser) -> None:
    """Add the arguments shared by every ``translate`` verb."""
    parser.add_argument("src", nargs="+", help="source game directory")
    parser.add_argument(
        "--output",
        "-o",
        help="output directory (default: current directory, creates tl/<language>/)",
    )
    parser.add_argument(
        "--language",
        "-l",
        required=True,
        help="target language code (e.g. chinese, japanese)",
    )
    parser.add_argument(
        "--no-dialogues",
        action="store_true",
        help="skip dialogue translations",
    )
    parser.add_argument(
        "--no-strings",
        action="store_true",
        help="skip string translations",
    )


def _print_translate_stats(stats: dict) -> None:
    fate = "kept" if stats["stale_kept"] else "dropped"
    for key, label in (("dialogues", "dialogues"), ("strings", "strings")):
        if not stats[f"{key}_found"]:
            continue
        stale = stats[f"{key}_stale"]
        note = f", {stale} stale {fate}" if stale else ""
        print(
            f"{label + ':':<11}{stats[f'{key}_found']} total, "
            f"{stats[f'{key}_written']} to translate, "
            f"{stats[f'{key}_kept']} kept{note}"
        )
    todo = stats["dialogues_written"] + stats["strings_written"]
    if todo:
        print(f"marked {todo} entries with {TODO_MARK!r}")
    print(f"tl dir:    {stats['tl_dir']}")


def translate_extract(
    srcs: list[str],
    language: str,
    output: str | None = None,
    **kwargs,
):
    """
    extract translations from rpy files, keeping the ones already written.
    """
    for src in srcs:
        # Default output to current directory, extract_translations will create tl/{language}/
        stats = extract_translations(
            game_dir=src,
            output_dir=output or ".",
            language=language,
            include_dialogues=kwargs.get("include_dialogues", True),
            include_strings=kwargs.get("include_strings", True),
            empty_translation=kwargs.get("empty_translation", False),
            keep_stale=kwargs.get("keep_stale", False),
        )
        _print_translate_stats(stats)


def translate_status(
    srcs: list[str],
    language: str,
    output: str | None = None,
    **kwargs,
):
    """
    report translation progress and stale entries.
    """
    for src in srcs:
        info = translation_stats(
            game_dir=src,
            output_dir=output or ".",
            language=language,
            include_dialogues=kwargs.get("include_dialogues", True),
            include_strings=kwargs.get("include_strings", True),
        )
        if kwargs.get("json"):
            print(json.dumps(info, indent=2))
            continue
        print(f"tl dir:    {info['tl_dir']}  ({info['files']} file(s))")
        for key in ("dialogues", "strings"):
            counts = info[key]
            print(
                f"{key + ':':<11}{counts['total']} total, "
                f"{counts['translated']} translated, "
                f"{counts['pending']} pending, "
                f"{counts['missing']} missing, "
                f"{counts['stale']} stale"
            )


def apk_extract(apk_path: str, **kwargs):
    """
    Extract Ren'Py game from Android APK file.
    """
    extract_apk(
        apk_path=apk_path,
        output_dir=kwargs.get("output"),
    )


SECURITY_WARNING = (
    "\033[33mSecurity Warning: This tool uses a restricted pickle unpickler with "
    "whitelist-based class loading to mitigate arbitrary code execution risks. "
    "However, no safeguard is perfect. Only process files from trusted sources.\033[0m"
)


class Parser(argparse.ArgumentParser):
    """Keep the line breaks in ``epilog`` so examples stay readable."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        super().__init__(*args, **kwargs)


def main():
    """
    command line tool entry.
    """
    logging.basicConfig(level=logging.INFO)

    argparser = Parser(
        prog="rpycdec",
        epilog=(
            "examples:\n"
            "  rpycdec rpa list game/archive.rpa\n"
            "  rpycdec rpa unpack game/archive.rpa -o out/\n"
            "  rpycdec rpa pack out/ -o game/archive.rpa\n"
            "  rpycdec rpyc decompile out/ -o game/\n"
            "  rpycdec persistent get persistent '$.current_activation'\n"
            "\n"
            "run 'rpycdec <subcommand> <action> --help' for more, e.g.\n"
            "  rpycdec save set --help"
        ),
    )
    argparser.add_argument(
        "--verbose", "-v", action="store_true", help="verbose output"
    )
    argparser.add_argument(
        "--version", action="version", version=f"%(prog)s {get_version()}"
    )
    subparsers = argparser.add_subparsers(
        title="subcommands", dest="command", help="subcommand help"
    )

    rpyc_parser = subparsers.add_parser(
        "rpyc",
        help="decompile or inspect compiled scripts",
        epilog=workflow(
            (
                "pull the scripts out of an archive",
                "rpycdec rpa unpack game/scripts.rpa -o game/ -s .rpyc",
            ),
            ("decompile them to readable .rpy", "rpycdec rpyc decompile game/ -o src/"),
            (
                "check what a compiled file really contains, or diff two builds",
                "rpycdec rpyc dump old/script.rpyc new/script.rpyc",
            ),
        ),
    )
    rpyc_actions = rpyc_parser.add_subparsers(
        dest="action", title="actions", required=True
    )

    rpyc_decompile_parser = rpyc_actions.add_parser(
        "decompile",
        help="decompile rpyc files",
        epilog=(
            "examples:\n"
            "  rpycdec rpyc decompile script.rpyc\n"
            "  rpycdec rpyc decompile game/ -o decompiled/\n"
            "  rpycdec rpyc decompile script.rpyc -d\n"
            "  rpycdec rpyc decompile script.rpyc --prefer-slot 2"
        ),
    )
    rpyc_decompile_parser.add_argument("src", nargs="+", help="rpyc file or directory")
    rpyc_decompile_parser.add_argument(
        "--output",
        "-o",
        help="output path",
    )
    rpyc_decompile_parser.add_argument(
        "--disassemble", "-d", action="store_true", help="disassemble rpyc file"
    )
    rpyc_decompile_parser.add_argument(
        "--prefer-slot",
        type=slot_preference,
        metavar="SLOT",
        help=(
            "read this rpyc slot first: 1/original or 2/translated "
            "(default: 1, the other slot is the fallback)"
        ),
    )
    rpyc_decompile_parser.set_defaults(
        func=lambda args: rpyc_decompile_files(args.src, **vars(args))
    )

    rpyc_dump_parser = rpyc_actions.add_parser(
        "dump",
        help="print rpyc structure, or diff it against another one",
        epilog=(
            "examples:\n"
            "  rpycdec rpyc dump script.rpyc\n"
            "  rpycdec rpyc dump script.rpyc rebuilt.rpyc"
        ),
    )
    rpyc_dump_parser.add_argument("src", help="rpyc file")
    rpyc_dump_parser.add_argument(
        "other", nargs="?", help="rpyc file to compare against"
    )
    rpyc_dump_parser.set_defaults(func=lambda args: rpyc_dump_ast(**vars(args)))

    rpa_parser = subparsers.add_parser(
        "rpa",
        help="inspect, unpack or build RPA archives",
        epilog=workflow(
            ("see what the archive holds", "rpycdec rpa list game/archive.rpa"),
            (
                "unpack it (sealed RPA-4.0 needs --key, slots need --slot-key)",
                "rpycdec rpa unpack game/archive.rpa -o work/",
            ),
            (
                "edit work/, keeping the same relative paths",
                "rpycdec rpyc decompile work/ -o src/",
            ),
            (
                "pack it back under the original name",
                "rpycdec rpa pack work/ -o game/archive.rpa",
            ),
        ),
    )
    rpa_actions = rpa_parser.add_subparsers(
        dest="action", title="actions", required=True
    )

    rpa_list_parser = rpa_actions.add_parser(
        "list",
        help="list archive contents",
        epilog=(
            "examples:\n"
            "  rpycdec rpa list archive.rpa\n"
            "  rpycdec rpa list archive.rpa -s .rpyc .rpy\n"
            "  rpycdec rpa list archive.rpa -e '^game/.*\\.rpy$'"
        ),
    )
    rpa_list_parser.add_argument("file", help="rpa archive")
    add_archive_filters(rpa_list_parser)
    rpa_list_parser.set_defaults(
        func=lambda args: rpa_list_file(args.file, **vars(args))
    )

    rpa_unpack_parser = rpa_actions.add_parser(
        "unpack",
        help="extract archive contents",
        epilog=(
            "examples:\n"
            "  rpycdec rpa unpack archive.rpa -o out/\n"
            "  rpycdec rpa unpack archive.rpa -s .rpyc .rpy\n"
            "  rpycdec rpa unpack archive.rpa -e '^game/' -o out/\n"
            "  rpycdec rpa unpack scripts.rpa -o game/ --key <hex32>\n"
            "  rpycdec rpa unpack scripts.rpa -o game/ --key <hex32> "
            "--slot-key <hex32>\n"
            "  rpycdec rpa unpack archive.rpa --raw  # keep the ciphertext"
        ),
    )
    rpa_unpack_parser.add_argument("file", help="rpa archive")
    rpa_unpack_parser.add_argument(
        "--output",
        "-o",
        help="output path",
    )
    rpa_unpack_parser.add_argument(
        "--raw",
        action="store_true",
        help=(
            "write sealed RPA-4.0 members without decrypting them "
            "(the stored bytes are ciphertext)"
        ),
    )
    rpa_unpack_parser.add_argument(
        "--cipher",
        choices=sorted(CIPHERS),
        default="chacha20",
        help="member cipher for sealed RPA-4.0 (default: chacha20)",
    )
    rpa_unpack_parser.add_argument(
        "--key",
        type=hex_key,
        metavar="HEX",
        help="key for sealed RPA-4.0 members",
    )
    rpa_unpack_parser.add_argument(
        "--slot-cipher",
        choices=sorted(CIPHERS),
        default="chacha20",
        help="cipher for sealed .rpyc slots (default: chacha20)",
    )
    rpa_unpack_parser.add_argument(
        "--slot-key",
        type=hex_key,
        metavar="HEX",
        help="key for sealed .rpyc slots; without it slots are left sealed",
    )
    add_archive_filters(rpa_unpack_parser)
    rpa_unpack_parser.set_defaults(
        func=lambda args: rpa_unpack_file(args.file, **vars(args))
    )

    rpa_pack_parser = rpa_actions.add_parser(
        "pack",
        help="build an RPA-3.0 or sealed RPA-4.0 archive",
        epilog=(
            "examples:\n"
            "  rpycdec rpa pack game/ -o game.rpa\n"
            "  rpycdec rpa pack game/*.rpyc -o scripts.rpa --base game\n"
            "  rpycdec rpa pack game/ -o sealed.rpa --format 4 --key <hex32>\n"
            "  rpycdec rpa pack game/ -o sealed.rpa --format 4 --key <hex32> "
            "--slot-key <hex32> --role scripts"
        ),
    )
    rpa_pack_parser.add_argument("src", nargs="+", help="file or directory to add")
    rpa_pack_parser.add_argument(
        "--output",
        "-o",
        required=True,
        help="output .rpa archive path",
    )
    rpa_pack_parser.add_argument(
        "--format",
        type=int,
        choices=(3, 4),
        default=3,
        help="archive format to write (default: 3)",
    )
    rpa_pack_parser.add_argument(
        "--cipher",
        choices=sorted(CIPHERS),
        default="chacha20",
        help="member cipher for --format 4 (default: chacha20)",
    )
    rpa_pack_parser.add_argument(
        "--key",
        type=hex_key,
        metavar="HEX",
        help="key for sealed RPA-4.0 members, required by --format 4",
    )
    rpa_pack_parser.add_argument(
        "--slot-cipher",
        choices=sorted(CIPHERS),
        default="chacha20",
        help="cipher used to seal .rpyc slots (default: chacha20)",
    )
    rpa_pack_parser.add_argument(
        "--slot-key",
        type=hex_key,
        metavar="HEX",
        help=("key used to seal .rpyc slots; without it slots are stored as-is"),
    )
    rpa_pack_parser.add_argument(
        "--role",
        default="assets",
        help="archive role recorded in the RPA-4.0 index (default: assets)",
    )
    rpa_pack_parser.add_argument(
        "--release",
        default="",
        help="release id recorded in the RPA-4.0 index",
    )
    rpa_pack_parser.add_argument(
        "--base",
        help=(
            "base directory for archive names "
            "(default: source directory for a single directory, otherwise common parent)"
        ),
    )
    rpa_pack_parser.set_defaults(func=lambda args: rpa_pack_archive(**vars(args)))

    apk_parser = subparsers.add_parser(
        "apk",
        help="work with Android APK builds",
        epilog=workflow(
            ("pull the game out of the APK", "rpycdec apk extract game.apk -o game/"),
            (
                "the .rpa archives land in game/game/, unpack them",
                "rpycdec rpa unpack game/game/archive.rpa -o game/game/",
            ),
            (
                "decompile the scripts",
                "rpycdec rpyc decompile game/game/ -o src/",
            ),
        ),
    )
    apk_actions = apk_parser.add_subparsers(
        dest="action", title="actions", required=True
    )
    apk_extract_parser = apk_actions.add_parser(
        "extract",
        help="pull the game out of an Android APK",
        epilog=(
            "examples:\n"
            "  rpycdec apk extract game.apk\n"
            "  rpycdec apk extract game.apk -o game/"
        ),
    )
    apk_extract_parser.add_argument("apk", help="Android APK file path")
    apk_extract_parser.add_argument(
        "--output",
        "-o",
        help="output directory (default: APK filename without extension)",
    )
    apk_extract_parser.set_defaults(
        func=lambda args: apk_extract(args.apk, **vars(args))
    )

    translate_parser = subparsers.add_parser(
        "translate",
        help="extract translations from rpy files",
        epilog=workflow(
            (
                "get the scripts out of the archive (translate reads .rpyc directly)",
                "rpycdec rpa unpack game/scripts.rpa -o game/",
            ),
            (
                "write templates into game/tl/<language>/",
                "rpycdec translate extract game/ -l chinese -o game/",
            ),
            (
                "replace every '# TODO' line and the text under it",
                "edit game/tl/chinese/*.rpy",
            ),
            (
                "check progress and stale entries at any time",
                "rpycdec translate stats game/ -l chinese -o game/",
            ),
            (
                "after a game update, run extract again; finished lines are kept",
                "rpycdec translate extract game/ -l chinese -o game/",
            ),
        ),
    )
    translate_actions = translate_parser.add_subparsers(
        dest="action", title="actions", required=True
    )
    translate_extract_parser = translate_actions.add_parser(
        "extract",
        help="write translations to tl/<language>/ and keep the done ones",
        description=(
            "Entries already translated in tl/<language>/ are kept as they are;\n"
            "new or still-untranslated ones are written with a '# TODO' marker.\n"
            "Running this again after a game update is safe."
        ),
        epilog=(
            "examples:\n"
            "  rpycdec translate extract game/ -l chinese\n"
            "  rpycdec translate extract game/ -l chinese -o game/\n"
            "  rpycdec translate extract game/ -l chinese --keep-stale\n"
            "  rpycdec translate extract game/ -l chinese --no-strings --empty"
        ),
    )
    add_translate_args(translate_extract_parser)
    translate_extract_parser.add_argument(
        "--empty",
        action="store_true",
        help="leave untranslated entries empty instead of copying the original",
    )
    translate_extract_parser.add_argument(
        "--keep-stale",
        action="store_true",
        help=(
            "append entries the game no longer contains instead of dropping "
            "them, so old translations are not lost"
        ),
    )
    translate_extract_parser.set_defaults(
        func=lambda args: translate_extract(
            args.src,
            args.language,
            output=args.output,
            include_dialogues=not args.no_dialogues,
            include_strings=not args.no_strings,
            empty_translation=args.empty,
            keep_stale=args.keep_stale,
        )
    )

    translate_stats_parser = translate_actions.add_parser(
        "stats",
        help="report progress and stale entries (read-only)",
        description=(
            "Compares the game against tl/<language>/ without writing anything.\n"
            "An entry counts as translated only when its text differs from the\n"
            "source, so untouched copies show up as pending. Stale entries exist\n"
            "in the tl files but no longer match anything in the game."
        ),
        epilog=(
            "examples:\n"
            "  rpycdec translate stats game/ -l chinese -o game/\n"
            "  rpycdec translate stats game/ -l chinese -o game/ --json"
        ),
    )
    add_translate_args(translate_stats_parser)
    translate_stats_parser.add_argument(
        "--json", action="store_true", help="machine-readable output"
    )
    translate_stats_parser.set_defaults(
        func=lambda args: translate_status(
            args.src,
            args.language,
            output=args.output,
            include_dialogues=not args.no_dialogues,
            include_strings=not args.no_strings,
            json=args.json,
        )
    )

    save_parser = subparsers.add_parser(
        "save",
        help="inspect or edit save files",
        epilog=workflow(
            ("find the path you want", "rpycdec save list 1-1-LT1.save -q money"),
            (
                "read it",
                "rpycdec save get 1-1-LT1.save \"$['store.hero_money']\"",
            ),
            (
                "write it back, re-signing so the game does not prompt",
                "rpycdec save set 1-1-LT1.save \"$['store.hero_money']=999\" \\\n"
                "    -k <save dir>/tokens/security_keys.txt",
            ),
        ),
    )
    save_actions = save_parser.add_subparsers(
        dest="action", title="actions", required=True
    )
    save_list_parser = save_actions.add_parser(
        "list",
        help="list or search save data",
        epilog=(
            "examples:\n"
            "  rpycdec save list 1-1-LT1.save\n"
            "  rpycdec save list 1-1-LT1.save -q money\n"
            "  rpycdec save list 1-1-LT1.save \"$['store.event']\" --depth 1\n"
            "  rpycdec save list 1-1-LT1.save --limit 20 --json"
        ),
    )
    add_state_query_args(save_list_parser, "save file")
    save_list_parser.set_defaults(func=lambda args: save_list(**vars(args)))

    save_get_parser = save_actions.add_parser(
        "get",
        help="print one value",
        epilog=(
            "examples:\n"
            "  rpycdec save get 1-1-LT1.save \"$['store.hero_money']\"\n"
            "  rpycdec save get 1-1-LT1.save \"$['store.event']\" --repr\n"
            "  rpycdec save get 1-1-LT1.save \"$['store.event']\" --json"
        ),
    )
    add_state_get_args(save_get_parser, "save file")
    save_get_parser.set_defaults(func=lambda args: save_get(**vars(args)))

    save_set_parser = save_actions.add_parser(
        "set",
        help="set one or more values",
        epilog=(
            "examples:\n"
            "  rpycdec save set 1-1-LT1.save \"$['store.hero_money']=999\"\n"
            "  rpycdec save set 1-1-LT1.save "
            "\"$['store.hero_money']=999\" \"$['store.rent']=0\"\n"
            "  rpycdec save set 1-1-LT1.save \"$['store.hero_money']=999\" "
            "-k ~/Library/RenPy/tokens/security_keys.txt\n"
            "  rpycdec save set 1-1-LT1.save \"$['store.hero_money']=999\" "
            "-o fixed.save"
        ),
    )
    add_state_set_args(save_set_parser, "save file")
    save_set_parser.add_argument("--key", "-k", help="security_keys.txt for re-signing")
    save_set_parser.set_defaults(func=lambda args: save_set(**vars(args)))

    save_genkey_parser = save_actions.add_parser(
        "genkey",
        help="generate a new signing key (requires ecdsa library)",
        description=(
            "Generate an ECDSA NIST256p key pair in Ren'Py's security_keys.txt\n"
            "format (a 'signing-key <private> <public>' line, both DER/base64).\n"
            "Install the file as <save dir>/tokens/security_keys.txt so saves\n"
            "signed with it are trusted. Usually unnecessary: reuse the key\n"
            "Ren'Py already generated there."
        ),
        epilog=(
            "examples:\n"
            "  rpycdec save genkey\n"
            "  rpycdec save genkey my_keys.txt\n"
            "  rpycdec save set 1-1-LT1.save \"$['store.hero_money']=999\" "
            "-k my_keys.txt"
        ),
    )
    save_genkey_parser.add_argument(
        "output",
        nargs="?",
        default="security_keys.txt",
        help="output key file path (default: security_keys.txt)",
    )
    save_genkey_parser.set_defaults(func=lambda args: generate_new_key(args.output))

    persistent_parser = subparsers.add_parser(
        "persistent",
        help="inspect or edit persistent data",
        epilog=workflow(
            ("see which flags exist", "rpycdec persistent list persistent --depth 1"),
            ("read one", "rpycdec persistent get persistent '$.current_activation'"),
            (
                "write one back (a .bak copy is kept)",
                "rpycdec persistent set persistent '$.activated=true'",
            ),
            (
                "note: the game rewrites this file at startup, so edits may be reset",
                "",
            ),
        ),
    )
    persistent_actions = persistent_parser.add_subparsers(
        dest="action", title="actions", required=True
    )
    persistent_list_parser = persistent_actions.add_parser(
        "list",
        help="list or search persistent data",
        epilog=(
            "examples:\n"
            "  rpycdec persistent list persistent\n"
            "  rpycdec persistent list persistent -q activation\n"
            "  rpycdec persistent list persistent '$.seen_images' --depth 1"
        ),
    )
    add_state_query_args(persistent_list_parser, "persistent file")
    persistent_list_parser.set_defaults(func=lambda args: persistent_list(**vars(args)))

    persistent_get_parser = persistent_actions.add_parser(
        "get",
        help="print one value",
        epilog=(
            "examples:\n"
            "  rpycdec persistent get persistent '$.current_activation'\n"
            "  rpycdec persistent get persistent '$.activated' --json"
        ),
    )
    add_state_get_args(persistent_get_parser, "persistent file")
    persistent_get_parser.set_defaults(func=lambda args: persistent_get(**vars(args)))

    persistent_set_parser = persistent_actions.add_parser(
        "set",
        help="set one or more values",
        epilog=(
            "examples:\n"
            "  rpycdec persistent set persistent '$.activated=true'\n"
            "  rpycdec persistent set persistent "
            "'$.current_activation=\"ANBU\"' '$.activated=true'\n"
            "  rpycdec persistent set persistent '$.activated=true' -o copy"
        ),
    )
    add_state_set_args(persistent_set_parser, "persistent file")
    persistent_set_parser.set_defaults(func=lambda args: persistent_set(**vars(args)))

    args = argparser.parse_args()
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    if not args.command:
        argparser.print_help()
        return

    # Show security warning for commands that process pickle data
    if args.command in ("rpyc", "rpa", "save", "persistent") and not os.environ.get(
        "RPYCDEC_NO_WARNING"
    ):
        print(SECURITY_WARNING, file=sys.stderr)

    args.func(args)
