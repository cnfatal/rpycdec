import ast
import collections
import datetime
import hashlib
import logging
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Optional

import renpy.ast
from rpycdec import stmts, utils

logger = logging.getLogger(__name__)


# ============================================================================
# Translation Extraction Data Structures
# ============================================================================


@dataclass
class DialogueTranslation:
    """Dialogue translation item - generates translate {identifier}: format"""

    identifier: str  # Translation identifier e.g. "start_a1b2c3d4"
    filename: str  # Source file
    linenumber: int  # Line number
    who: Optional[str]  # Speaker
    what: str  # Dialogue content
    code: str  # Original code (for comments)


@dataclass
class StringTranslation:
    """String translation item - generates translate strings: format"""

    filename: str
    linenumber: int
    text: str  # Text to translate
    source: str = "string"  # Source: "menu", "string", "screen", etc.


@dataclass
class WriteStats:
    """How many translation blocks were written fresh versus kept from before."""

    written: int = 0
    kept: int = 0


@dataclass
class TranslationMemory:
    """Translations already on disk, kept per file so stale ones stay in place.

    ``by_file`` maps a ``tl/<language>/`` relative path to that file's
    ``(identifier -> block body, old text -> raw new literal)`` pair.
    """

    by_file: dict[str, tuple[dict[str, str], dict[str, str]]] = field(
        default_factory=dict
    )

    def file_for(self, name: str) -> tuple[dict[str, str], dict[str, str]]:
        return self.by_file.get(name, ({}, {}))

    @property
    def dialogues(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for block_dialogues, _ in self.by_file.values():
            merged.update(block_dialogues)
        return merged

    @property
    def strings(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for _, block_strings in self.by_file.values():
            merged.update(block_strings)
        return merged


# ``translate chinese start_ab12cd34:`` - group 2 is the identifier, or
# ``strings`` for the shared string table.
_BLOCK_HEADER = re.compile(r"^translate\s+(\S+)\s+(\S+):\s*$")

# ``old "..."`` / ``new "..."`` inside a strings block.
_STRING_LINE = re.compile(r'^(old|new)\s+"(.*)"\s*$')

# A Say line: an optional speaker followed by one quoted string. The speaker is
# either a character variable or, for a one-off name, a quoted string itself.
_SAY_LINE = re.compile(r'^(?:[A-Za-z_]\w*|"(?:[^"\\]|\\.)*")?\s*"(.*)"\s*$')

# Marker written above every entry that still needs work.
TODO_MARK = "# TODO"


@dataclass
class TranslationExtractor:
    """Extract translation content from AST"""

    label: Optional[str] = None
    identifiers: set[str] = field(default_factory=set)
    dialogues: list[DialogueTranslation] = field(default_factory=list)
    strings: list[StringTranslation] = field(default_factory=list)
    _seen_strings: set[str] = field(default_factory=set)

    def extract_file(self, filename: str, nodes: list[renpy.ast.Node]) -> None:
        """Extract translations from a single file"""
        for node in self._walk_nodes(nodes):
            self._process_node(node, filename)

    def _walk_nodes(self, nodes: list[renpy.ast.Node]) -> Iterator[renpy.ast.Node]:
        """Recursively walk all nodes"""
        if not nodes:
            return

        for node in nodes:
            yield node

            # Handle different node types - each node type should only be processed once
            if isinstance(node, renpy.ast.If):
                # If node has entries with blocks
                for _, block in node.entries:
                    if block:
                        yield from self._walk_nodes(block)

            elif isinstance(node, renpy.ast.Menu):
                # Menu node has items with blocks
                for _, _, block in node.items:
                    if block:
                        yield from self._walk_nodes(block)

            elif isinstance(node, renpy.ast.UserStatement):
                # UserStatement may have code_block and subparses
                if hasattr(node, "code_block") and node.code_block:
                    yield from self._walk_nodes(node.code_block)
                if hasattr(node, "subparses") and node.subparses:
                    for subparse in node.subparses:
                        if hasattr(subparse, "block") and subparse.block:
                            yield from self._walk_nodes(subparse.block)

            elif hasattr(node, "block") and node.block:
                # Generic block handling for Label, While, Init, Translate, etc.
                yield from self._walk_nodes(node.block)

    def _process_node(self, node: renpy.ast.Node, filename: str) -> None:
        """Process a single node"""
        # Track label
        if isinstance(node, renpy.ast.Label):
            if not getattr(node, "hide", False):
                name = (
                    node.get_name()
                    if hasattr(node, "get_name")
                    else getattr(node, "name", None)
                )
                if name and isinstance(name, str) and not name.startswith("_"):
                    self.label = name

        # Say node -> dialogue translation
        if isinstance(node, renpy.ast.Say):
            self._extract_say(node, filename)

        # TranslateSay node - already translated, skip
        elif isinstance(node, renpy.ast.TranslateSay):
            self._extract_translate_say(node, filename)

        # Menu node -> string translation
        elif isinstance(node, renpy.ast.Menu):
            self._extract_menu(node, filename)

        # UserStatement node -> string translation
        elif isinstance(node, renpy.ast.UserStatement):
            self._extract_user_statement(node, filename)

    def _extract_say(self, node: renpy.ast.Say, filename: str) -> None:
        """Extract Say node"""
        what = getattr(node, "what", None)
        if not what:
            return

        identifier = self._generate_identifier(node)
        who = getattr(node, "who", None)

        self.dialogues.append(
            DialogueTranslation(
                identifier=identifier,
                filename=filename,
                linenumber=node.linenumber,
                who=who,
                what=what,
                code=node.get_code(),
            )
        )

    def _extract_translate_say(
        self, node: renpy.ast.TranslateSay, filename: str
    ) -> None:
        """Extract a say that the game already wrapped in a translate block.

        Ren'Py 7 keeps the body of ``translate <language> <identifier>:`` as a
        TranslateSay carrying the say's own fields, so the identifier is reused
        as is and the text is what the game displays today.
        """
        what = getattr(node, "what", None)
        identifier = getattr(node, "identifier", None)
        if not what or not identifier or not isinstance(what, str):
            # the `translate say "old" "new"` form has neither field
            return
        if identifier in self.identifiers:
            return

        self.identifiers.add(identifier)
        who = getattr(node, "who", None)
        # the comment above each block is one line, so newlines are escaped
        literal = quote_unicode(what)
        code = f'{who} "{literal}"' if who else f'"{literal}"'
        self.dialogues.append(
            DialogueTranslation(
                identifier=identifier,
                filename=filename,
                linenumber=node.linenumber,
                who=who,
                what=what,
                code=code,
            )
        )

    def _extract_menu(self, node: renpy.ast.Menu, filename: str) -> None:
        """Extract Menu node options"""
        items = getattr(node, "items", [])
        for caption, condition, block in items:
            if caption and caption not in self._seen_strings:
                self._seen_strings.add(caption)
                # Calculate correct line number
                if block:
                    line = block[0].linenumber - 1
                else:
                    line = node.linenumber

                self.strings.append(
                    StringTranslation(
                        filename=filename,
                        linenumber=line,
                        text=caption,
                        source="menu",
                    )
                )

    def _extract_user_statement(
        self, node: renpy.ast.UserStatement, filename: str
    ) -> None:
        """Extract strings from UserStatement node"""
        try:
            translation_strings = node.get_translation_strings()
            for item in translation_strings:
                if isinstance(item, tuple):
                    line, text = item
                else:
                    line, text = node.linenumber, item

                if text and text not in self._seen_strings:
                    self._seen_strings.add(text)
                    self.strings.append(
                        StringTranslation(
                            filename=filename,
                            linenumber=line,
                            text=text,
                            source="user_statement",
                        )
                    )
        except Exception:
            pass  # Some UserStatements may not implement get_translation_strings

    def _generate_identifier(self, node: renpy.ast.Node) -> str:
        """Generate translation identifier (Ren'Py compatible)"""
        # Check for explicit identifier
        explicit_id = getattr(node, "identifier", None)
        if explicit_id and getattr(node, "explicit_identifier", False):
            if explicit_id not in self.identifiers:
                self.identifiers.add(explicit_id)
                return explicit_id

        # Calculate MD5
        code = node.get_code()
        md5 = hashlib.md5()
        md5.update((code + "\r\n").encode("utf-8"))
        digest = md5.hexdigest()[:8]

        identifier = unique_identifier(self.label, digest, self.identifiers)
        self.identifiers.add(identifier)
        return identifier


# ============================================================================
# Helper Functions
# ============================================================================


def unique_identifier(
    label: str | None, digest: str, existing_identifiers: set | None = None
) -> str:
    """Generate a unique translation identifier"""
    if existing_identifiers is None:
        existing_identifiers = set()
    if label is None:
        base = digest
    else:
        base = label.replace(".", "_") + "_" + digest
    i = 0
    suffix = ""
    while True:
        identifier = base + suffix
        if identifier not in existing_identifiers:
            break
        i += 1
        suffix = "_{0}".format(i)
    return identifier


# ============================================================================
# Translation File Generation
# ============================================================================


def quote_unicode(s: str) -> str:
    """Escape special characters in string"""
    s = s.replace("\\", "\\\\")
    s = s.replace('"', '\\"')
    s = s.replace("\a", "\\a")
    s = s.replace("\b", "\\b")
    s = s.replace("\f", "\\f")
    s = s.replace("\n", "\\n")
    s = s.replace("\r", "\\r")
    s = s.replace("\t", "\\t")
    s = s.replace("\v", "\\v")
    return s


def elide_filename(filename: str, game_dir: str = "") -> str:
    """Simplify filename for comments"""
    if game_dir and filename.startswith(game_dir):
        filename = filename[len(game_dir) :].lstrip(os.sep)
    # Convert .rpyc to .rpy for display
    if filename.endswith(".rpyc"):
        filename = filename[:-1]
    elif filename.endswith(".rpymc"):
        filename = filename[:-1]
    return filename


def get_translation_filename(source_filename: str) -> str:
    """Generate translation filename from source filename, preserving directory structure"""
    # Remove .rpyc/.rpymc compiled suffix to get the source .rpy/.rpym extension
    if source_filename.endswith(".rpyc"):
        return source_filename[:-1]
    elif source_filename.endswith(".rpymc"):
        return source_filename[:-1]
    return source_filename


def unquote(text: str) -> Optional[str]:
    """Decode the inside of a ``"..."`` literal, or None if it is not valid."""
    try:
        value = ast.literal_eval('"' + text + '"')
    except (SyntaxError, ValueError):
        return None
    return value if isinstance(value, str) else None


def say_literal(body: str) -> Optional[str]:
    """Return the quoted text of the last Say line in a translation block."""
    literal = None
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _SAY_LINE.match(stripped)
        if match:
            literal = match.group(1)
    return literal


def dialogue_is_translated(body: str, source: str) -> bool:
    """True when a kept block's text differs from the original line."""
    if not body.strip():
        return False
    literal = say_literal(body)
    if literal is None:
        return True  # some other statement; keep it rather than clobber
    text = unquote(literal)
    if text is None:
        return True
    return text not in ("", source)


def string_is_translated(literal: str, source: str) -> bool:
    """True when a kept ``new "..."`` differs from its ``old`` text."""
    text = unquote(literal)
    if text is None:
        return True
    return text not in ("", source)


def strip_todo(body: str) -> str:
    """Drop the ``# TODO`` marker lines from a block that is now translated."""
    kept = [line for line in body.splitlines() if line.strip() != TODO_MARK]
    return "\n".join(kept).strip("\n")


def parse_tl_file(path: str) -> tuple[dict[str, str], dict[str, str]]:
    """Read a generated translation file.

    Returns ``(identifier -> block body, old text -> raw new literal)``. Blocks
    keep their original indentation so they can be written back untouched.
    """
    dialogues: dict[str, str] = {}
    strings: dict[str, str] = {}

    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()

    index = 0
    while index < len(lines):
        match = _BLOCK_HEADER.match(lines[index])
        index += 1
        if not match:
            continue

        identifier = match.group(2)
        body: list[str] = []
        while index < len(lines):
            line = lines[index]
            if line.strip() and not line[:1].isspace():
                break
            body.append(line)
            index += 1

        text = "\n".join(body).strip("\n")
        if identifier != "strings":
            dialogues[identifier] = text
            continue

        pending: Optional[str] = None
        for line in text.splitlines():
            pair = _STRING_LINE.match(line.strip())
            if not pair:
                continue
            kind, literal = pair.group(1), pair.group(2)
            if kind == "old":
                pending = unquote(literal)
            elif pending is not None:
                strings[pending] = literal
                pending = None

    return dialogues, strings


def load_translations(tl_dir: str) -> TranslationMemory:
    """Read every ``.rpy`` under a ``tl/<language>`` directory."""
    memory = TranslationMemory()

    if not os.path.isdir(tl_dir):
        return memory

    for root, _, names in os.walk(tl_dir):
        for name in sorted(names):
            if not name.endswith(".rpy"):
                continue
            path = os.path.join(root, name)
            memory.by_file[os.path.relpath(path, tl_dir)] = parse_tl_file(path)

    return memory


def write_dialogue_translations(
    dialogues: list[DialogueTranslation],
    output_dir: str,
    language: str,
    game_dir: str = "",
    empty_translation: bool = True,
    filter_func: Optional[Callable[[str], str]] = None,
    memory: Optional[TranslationMemory] = None,
    keep_stale: bool = False,
) -> dict[str, WriteStats]:
    """
    Generate dialogue translation files.

    Blocks already translated in *memory* are re-emitted as-is. With
    *keep_stale*, blocks whose identifier is gone from the game are appended
    to their original file instead of being dropped.

    Returns:
        dict: {filename: WriteStats} counts per file
    """
    # Group by source file
    by_file: dict[str, list[DialogueTranslation]] = collections.defaultdict(list)
    for d in dialogues:
        tl_filename = get_translation_filename(d.filename)
        by_file[tl_filename].append(d)

    result = {}

    for tl_filename, items in by_file.items():
        tl_path = os.path.join(output_dir, tl_filename)
        os.makedirs(
            os.path.dirname(tl_path) if os.path.dirname(tl_path) else output_dir,
            exist_ok=True,
        )

        previous_blocks = memory.file_for(tl_filename)[0] if memory else {}
        stats = WriteStats()

        with open(tl_path, "w", encoding="utf-8") as f:
            f.write(
                f"# Translation updated at {datetime.datetime.now().isoformat()}\n\n"
            )

            for item in items:
                # Write source file location comment
                elided = elide_filename(item.filename, game_dir)
                f.write(f"# {elided}:{item.linenumber}\n")

                # Write translate block
                f.write(f"translate {language} {item.identifier}:\n\n")

                kept = None
                previous = previous_blocks.get(item.identifier)
                if previous is not None and dialogue_is_translated(previous, item.what):
                    kept = strip_todo(previous)

                if kept is not None:
                    stats.kept += 1
                    f.write(f"{kept}\n\n")
                    continue

                stats.written += 1

                # Original line as a comment, then the marker, then the text
                f.write(f"    # {utils.strip_verbatim(item.code)}\n")
                f.write(f"    {TODO_MARK}\n")

                # Write translation content
                if empty_translation:
                    new_what = ""
                elif filter_func:
                    new_what = filter_func(item.what)
                else:
                    new_what = item.what

                # Generate translated code
                if item.who:
                    f.write(f'    {item.who} "{quote_unicode(new_what)}"\n')
                else:
                    f.write(f'    "{quote_unicode(new_what)}"\n')

                f.write("\n")

            if keep_stale:
                current = {item.identifier for item in items}
                stale = [
                    (identifier, body)
                    for identifier, body in previous_blocks.items()
                    if identifier not in current and dialogue_is_translated(body, "")
                ]
                if stale:
                    f.write(
                        "# No longer in the game; kept so the text is not lost.\n\n"
                    )
                    for identifier, body in sorted(stale):
                        f.write(f"translate {language} {identifier}:\n\n")
                        f.write(f"{body}\n\n")

        result[tl_filename] = stats
        logger.info(
            f"Wrote {stats.written} and kept {stats.kept} "
            f"dialogue translations to {tl_path}"
        )

    return result


def write_string_translations(
    strings: list[StringTranslation],
    output_dir: str,
    language: str,
    game_dir: str = "",
    empty_translation: bool = True,
    filter_func: Optional[Callable[[str], str]] = None,
    memory: Optional[TranslationMemory] = None,
    keep_stale: bool = False,
) -> WriteStats:
    """
    Generate string translation file.

    Entries already translated in *memory* are kept; with *keep_stale*, ``old``
    texts the game no longer contains are appended instead of being dropped.

    Returns:
        WriteStats: how many entries were written fresh and how many kept
    """
    stats = WriteStats()
    if not strings:
        return stats

    previous_strings = memory.strings if memory else {}
    tl_path = os.path.join(output_dir, "strings.rpy")

    with open(tl_path, "w", encoding="utf-8") as f:
        f.write(f"# Translation updated at {datetime.datetime.now().isoformat()}\n\n")
        f.write(f"translate {language} strings:\n\n")

        for item in strings:
            # Write source file location comment
            elided = elide_filename(item.filename, game_dir)
            f.write(f"    # {elided}:{item.linenumber}\n")

            old_text = quote_unicode(item.text)

            kept = None
            previous = previous_strings.get(item.text)
            if previous is not None and string_is_translated(previous, item.text):
                kept = previous

            if kept is not None:
                stats.kept += 1
                new_text = kept
            else:
                stats.written += 1
                f.write(f"    {TODO_MARK}\n")
                if empty_translation:
                    new_text = ""
                elif filter_func:
                    new_text = quote_unicode(filter_func(item.text))
                else:
                    new_text = old_text

            f.write(f'    old "{old_text}"\n')
            f.write(f'    new "{new_text}"\n\n')

        if keep_stale:
            current = {item.text for item in strings}
            stale = [
                (text, literal)
                for text, literal in previous_strings.items()
                if text not in current and string_is_translated(literal, "")
            ]
            if stale:
                f.write("    # No longer in the game; kept so the text is not lost.\n")
                for text, literal in sorted(stale):
                    f.write(f'    old "{quote_unicode(text)}"\n')
                    f.write(f'    new "{literal}"\n\n')

    logger.info(
        f"Wrote {stats.written} and kept {stats.kept} string translations to {tl_path}"
    )
    return stats


def collect_translations(
    game_dir: str,
    *,
    include_dialogues: bool = True,
    include_strings: bool = True,
) -> tuple[list[DialogueTranslation], list[StringTranslation], dict]:
    """Walk a game directory and gather every translatable item."""
    matches = utils.match_files(game_dir, r".*\.rpym?c$")
    logger.info(f"Found {len(matches)} rpyc files in {game_dir}")

    extractor = TranslationExtractor()
    for filename in matches:
        filepath = os.path.join(game_dir, filename)
        logger.info(f"Processing {filename}")
        try:
            loaded_stmts = stmts.load_file(filepath)
            if loaded_stmts:
                extractor.extract_file(filename, loaded_stmts)
        except Exception as e:
            logger.error(f"Failed to process {filename}: {e}")
            continue

    dialogues = extractor.dialogues if include_dialogues else []
    strings = extractor.strings if include_strings else []
    return dialogues, strings, {"files_processed": len(matches)}


def extract_translations(
    game_dir: str,
    output_dir: str,
    language: str,
    *,
    include_dialogues: bool = True,
    include_strings: bool = True,
    empty_translation: bool = True,
    filter_func: Optional[Callable[[str], str]] = None,
    keep_stale: bool = False,
) -> dict:
    """
    Extract translation templates from .rpyc files.

    Existing entries in tl/{language}/ are reused: a line whose text already
    differs from the source is written back untouched, everything else gets a
    ``# TODO`` marker and fresh text. Running this again is safe.

    Args:
        game_dir: Game directory (containing .rpyc files)
        output_dir: Output directory (will create tl/{language}/ structure)
        language: Target language code e.g. "chinese", "japanese"
        include_dialogues: Whether to extract dialogue translations
        include_strings: Whether to extract string translations
        empty_translation: True=new is empty, False=new copies old
        filter_func: Optional text filter/transform function
        keep_stale: Append entries the game no longer has instead of dropping

    Returns:
        dict: Extraction statistics
    """
    # Create output directory tl/{language}/
    tl_output_dir = os.path.join(output_dir, "tl", language)
    os.makedirs(tl_output_dir, exist_ok=True)

    memory = load_translations(tl_output_dir)
    known_dialogues = memory.dialogues
    known_strings = memory.strings

    dialogues, strings, stats = collect_translations(
        game_dir,
        include_dialogues=include_dialogues,
        include_strings=include_strings,
    )

    # Statistics
    stats.update(
        {
            "dialogues_found": len(dialogues),
            "strings_found": len(strings),
            "dialogues_written": 0,
            "dialogues_kept": 0,
            "dialogues_stale": 0,
            "strings_written": 0,
            "strings_kept": 0,
            "strings_stale": 0,
            "stale_kept": keep_stale,
            "tl_dir": tl_output_dir,
        }
    )

    if include_dialogues:
        current = {item.identifier for item in dialogues}
        stats["dialogues_stale"] = len(set(known_dialogues) - current)
    if include_strings:
        current_texts = {item.text for item in strings}
        stats["strings_stale"] = len(set(known_strings) - current_texts)

    # Generate translation files
    if include_dialogues and dialogues:
        dialogue_stats = write_dialogue_translations(
            dialogues,
            tl_output_dir,
            language,
            game_dir=game_dir,
            empty_translation=empty_translation,
            filter_func=filter_func,
            memory=memory,
            keep_stale=keep_stale,
        )
        stats["dialogues_written"] = sum(s.written for s in dialogue_stats.values())
        stats["dialogues_kept"] = sum(s.kept for s in dialogue_stats.values())
        stats["dialogue_files"] = {
            name: {"written": s.written, "kept": s.kept}
            for name, s in dialogue_stats.items()
        }

    if include_strings and strings:
        string_stats = write_string_translations(
            strings,
            tl_output_dir,
            language,
            game_dir=game_dir,
            empty_translation=empty_translation,
            filter_func=filter_func,
            memory=memory,
            keep_stale=keep_stale,
        )
        stats["strings_written"] = string_stats.written
        stats["strings_kept"] = string_stats.kept

    logger.info(
        f"Extraction complete: {stats['dialogues_written']} dialogues "
        f"({stats['dialogues_kept']} kept, {stats['dialogues_stale']} stale), "
        f"{stats['strings_written']} strings ({stats['strings_kept']} kept, "
        f"{stats['strings_stale']} stale) written to {tl_output_dir}"
    )

    return stats


def translation_stats(
    game_dir: str,
    output_dir: str,
    language: str,
    *,
    include_dialogues: bool = True,
    include_strings: bool = True,
) -> dict:
    """Compare the game's strings against an existing ``tl/<language>`` tree.

    An entry counts as translated when its text differs from the source, so
    entries still holding a copy of the original are reported as pending.
    """
    tl_dir = os.path.join(output_dir, "tl", language)
    memory = load_translations(tl_dir)
    known_dialogues = memory.dialogues
    known_strings = memory.strings
    dialogues, strings, _ = collect_translations(
        game_dir,
        include_dialogues=include_dialogues,
        include_strings=include_strings,
    )

    dialogue_ids = {item.identifier for item in dialogues}
    dialogue_counts = {
        "total": len(dialogues),
        "translated": 0,
        "pending": 0,
        "missing": 0,
        "stale": len(set(known_dialogues) - dialogue_ids),
    }
    for item in dialogues:
        body = known_dialogues.get(item.identifier)
        if body is None:
            dialogue_counts["missing"] += 1
        elif dialogue_is_translated(body, item.what):
            dialogue_counts["translated"] += 1
        else:
            dialogue_counts["pending"] += 1

    string_texts = {item.text for item in strings}
    string_counts = {
        "total": len(strings),
        "translated": 0,
        "pending": 0,
        "missing": 0,
        "stale": len(set(known_strings) - string_texts),
    }
    for item in strings:
        literal = known_strings.get(item.text)
        if literal is None:
            string_counts["missing"] += 1
        elif string_is_translated(literal, item.text):
            string_counts["translated"] += 1
        else:
            string_counts["pending"] += 1

    return {
        "tl_dir": tl_dir,
        "files": len(memory.by_file),
        "dialogues": dialogue_counts,
        "strings": string_counts,
    }
