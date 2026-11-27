import argparse
import logging
import os
import pprint
import re
import sys

from rpycdec.apk import extract_apk
from rpycdec.astdump import diff, dump_file
from rpycdec.ciphers import CIPHERS
from rpycdec.decompile import decompile
from rpycdec.rpa import create_rpa, extract_rpa, list_rpa, sealed_decryptor
from rpycdec.save import dump_save_info, extract_save, generate_new_key, restore_save
from rpycdec.stmts import slot_order
from rpycdec.translate import extract_translations

logger = logging.getLogger(__name__)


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


def translate_extract(
    srcs: list[str], language: str, output: str | None = None, **kwargs
):
    """
    extract translations from rpy files.
    """
    for src in srcs:
        # Default output to current directory, extract_translations will create tl/{language}/
        dest = output or "."
        extract_translations(
            game_dir=src,
            output_dir=dest,
            language=language,
            include_dialogues=kwargs.get("include_dialogues", True),
            include_strings=kwargs.get("include_strings", True),
            empty_translation=kwargs.get("empty_translation", False),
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


def main():
    """
    command line tool entry.
    """
    logging.basicConfig(level=logging.INFO)

    argparser = argparse.ArgumentParser()
    argparser.add_argument(
        "--verbose", "-v", action="store_true", help="verbose output"
    )
    subparsers = argparser.add_subparsers(
        title="subcommands", dest="command", help="subcommand help"
    )

    rpyc_parser = subparsers.add_parser(
        "rpyc", help="decompile or inspect compiled scripts"
    )
    rpyc_actions = rpyc_parser.add_subparsers(
        dest="action", title="actions", required=True
    )

    rpyc_decompile_parser = rpyc_actions.add_parser(
        "decompile", help="decompile rpyc files"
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
        "dump", help="print rpyc structure, or diff it against another one"
    )
    rpyc_dump_parser.add_argument("src", help="rpyc file")
    rpyc_dump_parser.add_argument(
        "other", nargs="?", help="rpyc file to compare against"
    )
    rpyc_dump_parser.set_defaults(func=lambda args: rpyc_dump_ast(**vars(args)))

    rpa_parser = subparsers.add_parser(
        "rpa", help="inspect, unpack or build RPA archives"
    )
    rpa_actions = rpa_parser.add_subparsers(
        dest="action", title="actions", required=True
    )

    rpa_list_parser = rpa_actions.add_parser("list", help="list archive contents")
    rpa_list_parser.add_argument("file", help="rpa archive")
    add_archive_filters(rpa_list_parser)
    rpa_list_parser.set_defaults(
        func=lambda args: rpa_list_file(args.file, **vars(args))
    )

    rpa_unpack_parser = rpa_actions.add_parser(
        "unpack", help="extract archive contents"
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
        "pack", help="build an RPA-3.0 or sealed RPA-4.0 archive"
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

    apk_parser = subparsers.add_parser("apk", help="work with Android APK builds")
    apk_actions = apk_parser.add_subparsers(
        dest="action", title="actions", required=True
    )
    apk_extract_parser = apk_actions.add_parser(
        "extract", help="pull the game out of an Android APK"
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
        "translate", help="extract translations from rpy files"
    )
    translate_actions = translate_parser.add_subparsers(
        dest="action", title="actions", required=True
    )
    translate_extract_parser = translate_actions.add_parser(
        "extract", help="write translations to tl/<language>/"
    )
    translate_extract_parser.add_argument(
        "src", nargs="+", help="source game directory"
    )
    translate_extract_parser.add_argument(
        "--output",
        "-o",
        help="output directory (default: current directory, creates tl/<language>/)",
    )
    translate_extract_parser.add_argument(
        "--language",
        "-l",
        required=True,
        help="target language code (e.g. chinese, japanese)",
    )
    translate_extract_parser.add_argument(
        "--no-dialogues",
        action="store_true",
        help="skip dialogue translations",
    )
    translate_extract_parser.add_argument(
        "--no-strings",
        action="store_true",
        help="skip string translations",
    )
    translate_extract_parser.add_argument(
        "--empty",
        action="store_true",
        help="generate empty translations (default: copy original)",
    )
    translate_extract_parser.set_defaults(
        func=lambda args: translate_extract(
            args.src,
            args.language,
            output=args.output,
            include_dialogues=not args.no_dialogues,
            include_strings=not args.no_strings,
            empty_translation=args.empty,
        )
    )

    save_parser = subparsers.add_parser("save", help="save operations")
    save_actions = save_parser.add_subparsers(
        dest="action", title="actions", required=True
    )
    save_extract_parser = save_actions.add_parser(
        "extract", help="extract save data to JSON files for editing"
    )
    save_extract_parser.add_argument("path", help="save-file path")
    save_extract_parser.add_argument("dest", nargs="?", help="extract to directory")
    save_extract_parser.add_argument(
        "--disassemble", "-d", action="store_true", help="print pickle disassembly"
    )
    save_extract_parser.add_argument(
        "--verbose", "-V", action="store_true", help="verbose class loading output"
    )
    save_extract_parser.set_defaults(
        func=lambda args: extract_save(
            args.path,
            args.dest or "",
            dissemble=args.disassemble,
            verbose=getattr(args, "verbose", False),
        )
    )

    save_restore_parser = save_actions.add_parser(
        "restore", help="restore save data from extracted JSON directory"
    )
    save_restore_parser.add_argument("path", help="extracted directory")
    save_restore_parser.add_argument("dest", nargs="?", help="restore to save-file")
    save_restore_parser.add_argument(
        "--key", "-k", help="path to security_keys.txt for re-signing"
    )
    save_restore_parser.set_defaults(
        func=lambda args: restore_save(
            args.path, args.dest or "", key_file=args.key or ""
        )
    )

    save_info_parser = save_actions.add_parser(
        "info", help="show save file information"
    )
    save_info_parser.add_argument("path", help="save-file path")
    save_info_parser.set_defaults(func=lambda args: dump_save_info(args.path))

    save_genkey_parser = save_actions.add_parser(
        "genkey", help="generate a new signing key (requires ecdsa library)"
    )
    save_genkey_parser.add_argument(
        "output",
        nargs="?",
        default="security_keys.txt",
        help="output key file path (default: security_keys.txt)",
    )
    save_genkey_parser.set_defaults(func=lambda args: generate_new_key(args.output))

    args = argparser.parse_args()
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    if not args.command:
        argparser.print_help()
        return

    # Show security warning for commands that process pickle data
    if args.command in ("rpyc", "rpa", "save") and not os.environ.get(
        "RPYCDEC_NO_WARNING"
    ):
        print(SECURITY_WARNING, file=sys.stderr)

    args.func(args)
