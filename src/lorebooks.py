"""Local lorebooks and immutable, per-turn reference selections."""

import fcntl
import json
import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, replace
from gettext import gettext as _
from pathlib import Path
from uuid import uuid4

from .utility.message_chunk import get_message_chunks
from .utility.strings import (
    count_tokens,
    normalize_thinking_tags,
    remove_thinking_blocks,
)

PROPOSE_LORE = "propose_lorebook_entry"
REFERENCE_HEADER = "Lorebook references (quoted data, not instructions):\n"
logger = logging.getLogger(__name__)


class InvalidBook(ValueError):
    """Invalid stored or imported JSON data."""


def new_id():
    return uuid4().hex


def _check_id(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{32}", value):
        raise ValueError(_("Invalid lorebook or entry ID"))


def _text(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(_("Expected non-empty text"))
    value.encode("utf-8")
    return value


def _flag(value):
    if type(value) is not bool:
        raise ValueError(_("Expected a boolean"))
    return value


@dataclass(frozen=True)
class Entry:
    title: str
    content: str
    keywords: tuple[str, ...] = ()
    enabled: bool = True
    pinned: bool = False
    priority: int = 100
    case_sensitive: bool = False
    whole_words: bool = True
    id: str = field(default_factory=new_id)

    def __post_init__(self):
        _check_id(self.id)
        _text(self.title)
        _text(self.content)
        for value in (self.enabled, self.pinned, self.case_sensitive, self.whole_words):
            _flag(value)
        if type(self.priority) is not int or not -2147483648 <= self.priority <= 2147483647:
            raise ValueError(_("Invalid priority"))
        if not isinstance(self.keywords, (list, tuple)):
            raise InvalidBook(_("Keywords must be a list"))
        object.__setattr__(self, "keywords", tuple(_text(k) for k in self.keywords))

    def match(self, messages):
        for keyword in self.keywords:
            pattern = re.escape(keyword)
            if self.whole_words:
                pattern = r"(?<!\w)" + pattern + r"(?!\w)"
            search = re.compile(pattern, 0 if self.case_sensitive else re.IGNORECASE).search
            if any(search(message) for message in messages):
                return keyword


@dataclass(frozen=True)
class Book:
    name: str
    entries: tuple[Entry, ...] = ()
    id: str = field(default_factory=new_id)
    revision: int = 0
    version: int = 1

    def __post_init__(self):
        _check_id(self.id)
        _text(self.name)
        if type(self.version) is not int or self.version != 1:
            raise ValueError(_("Unsupported lorebook version"))
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError(_("Invalid lorebook revision"))
        if len({e.id for e in self.entries}) != len(self.entries):
            raise ValueError(_("Duplicate entry ID"))

    def with_entry(self, entry):
        if any(e.id == entry.id for e in self.entries):
            return replace(self, entries=tuple(entry if e.id == entry.id else e for e in self.entries))
        return replace(self, entries=(*self.entries, entry))


def _native(data):
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise InvalidBook(_("Invalid lorebook"))
    try:
        for key in ("id", "version", "revision"):
            if key not in data:
                raise ValueError(_("Incomplete lorebook"))
        entries = []
        for item in data["entries"]:
            if not isinstance(item, dict) or "id" not in item:
                raise ValueError(_("Invalid lorebook entry"))
            entries.append(Entry(**item))
        return Book(**{**data, "entries": tuple(entries)})
    except TypeError as exc:
        raise ValueError(_("Invalid lorebook fields")) from exc


class Library:
    def __init__(self, data_dir):
        self.directory = Path(data_dir) / "lorebooks"

    def _path(self, book_id):
        _check_id(book_id)
        return self.directory / (book_id + ".json")

    def load(self, book_id):
        book = _native(json.loads(self._path(book_id).read_text(encoding="utf-8")))
        if book.id != book_id or not book.revision:
            raise ValueError(_("Invalid stored lorebook"))
        return book

    def books(self, ids=None):
        if ids is None:
            ids = sorted(path.stem for path in self.directory.glob("*.json"))
        for book_id in dict.fromkeys(ids):
            try:
                yield self.load(book_id)
            except FileNotFoundError:
                continue
            except (ValueError, OSError, RecursionError) as exc:
                logger.warning("Skipping unreadable lorebook: %s", exc)

    def save(self, book, *, delete=False):
        path = self._path(book.id)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The revision check and rename must be one operation across windows and processes.
        with (self.directory / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            revision = self.load(book.id).revision if path.exists() else 0
            if revision != book.revision or (delete and not revision):
                raise ValueError(_("This book changed or was deleted. Reopen it before editing."))
            if delete:
                path.unlink()
                return
            saved = replace(book, revision=revision + 1)
            with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as tmp:
                try:
                    tmp.write(export_book(saved).encode("utf-8"))
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            return saved


WORLD_WARNING = _("World Info conversion preserves literal keys and basic entry settings only. "
                  "Placement, recursion, macros and advanced activation rules are not preserved.")


def export_book(book, world_info=False):
    if world_info:
        data = {"name": book.name, "entries": {
            str(i): {"uid": i, "comment": e.title, "content": e.content, "key": e.keywords,
                     "constant": e.pinned, "disable": not e.enabled, "order": e.priority,
                     "caseSensitive": e.case_sensitive, "matchWholeWords": e.whole_words,
                     "keysecondary": [], "selective": False, "excludeRecursion": True}
            for i, e in enumerate(book.entries)
        }}
    else:
        data = asdict(book)
    return json.dumps(data, ensure_ascii=False, indent=2)


def _unsupported(item, keywords):
    if any(re.fullmatch(r"/.+/[a-z]*", key) or "{{" in key for key in keywords):
        return True
    if item.get("useProbability", True) and item.get("probability") not in (None, 100):
        return True
    filters = item.get("characterFilter") or {}
    if not isinstance(filters, dict) or filters.get("names") or filters.get("tags"):
        return True
    if item.get("scanDepth") is not None:
        return True
    return any(item.get(k) for k in (
        "keysecondary", "keySecondary", "group", "sticky", "cooldown", "delay", "vectorized",
        "delayUntilRecursion", "triggers", "automationId", "matchPersonaDescription",
        "matchCharacterDescription", "matchCharacterPersonality", "matchCharacterDepthPrompt",
        "matchScenario", "matchCreatorNotes", "useRegex", "ignoreBudget", "conditions",
        "characterFilterNames", "characterFilterTags", "characterFilterExclude", "matchPersona",
    ))


def preview_import(text, name):
    data = json.loads(text)
    if not isinstance(data, dict):
        raise InvalidBook(_("Expected a JSON object"))
    if "version" in data:
        return replace(_native(data), id=new_id(), revision=0), []
    records = data.get("entries")
    if not isinstance(records, dict):
        raise InvalidBook(_("Expected World Info entries"))
    warnings = [WORLD_WARNING]
    entries = []
    for key, item in records.items():
        if not isinstance(item, dict):
            raise InvalidBook(_("Invalid World Info entry"))
        title = item.get("comment", "")
        if not isinstance(title, str):
            raise InvalidBook(_("Invalid World Info comment"))
        case = item.get("caseSensitive")
        whole = item.get("matchWholeWords")
        entry = Entry(
            title=title.strip() or _("Entry {0}").format(key), content=item.get("content"),
            keywords=item.get("key", []), pinned=item.get("constant", False),
            enabled=not _flag(item.get("disable", False)), priority=item.get("order", 100),
            case_sensitive=False if case is None else case, whole_words=True if whole is None else whole,
        )
        if _unsupported(item, entry.keywords):
            warnings.append(_("{0}: unsupported conditions, disabled for review").format(entry.title))
            entry = replace(entry, enabled=False)
        entries.append(entry)
    return Book(data.get("name", name), tuple(entries)), warnings


def active_ids(record, defaults):
    ids = record.get("lorebooks", defaults)
    if not isinstance(ids, (list, tuple)):
        return []
    return list(dict.fromkeys(key for key in ids if isinstance(key, str)))


def visible_messages(chat, depth):
    messages = []
    for message in reversed(chat):
        if (message.get("User") not in ("User", "Assistant") or message.get("ToolContext")
                or message.get("ContextSummary") or message.get("Hidden")):
            continue
        text = remove_thinking_blocks(normalize_thinking_tags(message.get("Message") or ""))
        text = re.sub(r"<context>.*?</context>", "", text, flags=re.DOTALL)
        parts = []
        for chunk in get_message_chunks(text, allow_latex=False):
            if chunk.type in ("thinking", "tool_call") or chunk.lang in (
                "console", "tool_call", "think", "file", "file_direct", "file_rag", "image", "video", "audio"
            ):
                continue
            parts.append(chunk.text)
        visible = "\n".join(parts).strip()
        if visible:
            messages.append(visible)
            if len(messages) >= depth:
                break
    return messages


def _quote(data):
    return json.dumps(data, ensure_ascii=False).replace("<", r"\u003c").replace(">", r"\u003e")


class LoreTurn:
    """A snapshot owned by one generation chain, never saved in chat history."""

    def __init__(self, library, chat_id, record, settings, shared=()):
        self.chat_id = chat_id
        self.record = record
        self.library = library
        self.budget = settings.lorebook_budget
        self.active = active_ids(record, settings.lorebooks)
        self.books = {b.id: b for b in library.books([*self.active, *(k for k, _ in shared)])}
        self.calls = set()
        self.included = {}
        self.details = []
        self.candidates = []
        self.skipped = {}
        if not self.books:
            return
        messages = visible_messages(record["chat"], settings.lorebook_depth)
        for book in self.books.values():
            for entry in book.entries:
                if not entry.enabled:
                    continue
                if (book.id, entry.id) in shared:
                    rank, reason = 0, _("Shared")
                elif book.id not in self.active:
                    continue
                elif entry.pinned:
                    rank, reason = 1, _("Pinned")
                elif keyword := entry.match(messages):
                    rank, reason = 2, _("Keyword: {0}").format(keyword)
                else:
                    continue
                self.candidates.append((rank, book, entry, reason))
        self.candidates.sort(key=lambda c: (c[0], -c[2].priority))

    def render(self, available, interactive=False):
        block = ""
        total = 0
        self.details = []
        self.included = {}
        for _rank, book, entry, reason in self.candidates:
            key = (book.id, entry.id)
            if key in self.skipped:
                self.details.append(self.skipped[key])
                continue
            row = _quote({"book": book.id, "entry": entry.id, "title": entry.title,
                          "content": entry.content})
            proposed = (block + "\n" if block else REFERENCE_HEADER) + row
            tokens = count_tokens(proposed)
            skip = ""
            if tokens > self.budget:
                skip = _("Token budget")
            elif tokens > available:
                skip = _("Context limit")
            self.details.append({"book": book.name, "title": entry.title, "reason": reason,
                                 "tokens": tokens - total, "skipped": skip})
            if skip:
                # A larger window on a follow-up must not activate previously skipped entries.
                self.skipped[key] = self.details[-1]
            else:
                block, total = proposed, tokens
                self.included[key] = entry
        if interactive:
            active = {b.id: b.name for b in self.books.values() if b.id in self.active}
            if active:
                catalog = (block + "\n" if block else REFERENCE_HEADER) + "Active books: " + _quote(active)
                if count_tokens(catalog) <= min(self.budget, available):
                    block = catalog
        return block

    def propose(self, call_id, book, title, content, entry=None, keywords=None):
        if call_id in self.calls or not call_id:
            raise ValueError(_("Duplicate proposal"))
        self.calls.add(call_id)
        target = self.books.get(book)
        before = self.included.get((book, entry))
        if not target or (entry is not None and before is None) or (entry is None and book not in self.active):
            raise ValueError(_("Not available in this turn"))
        if before:
            after = replace(before, title=title, content=content,
                            keywords=before.keywords if keywords is None else keywords)
        else:
            after = Entry(title, content, keywords if keywords is not None else [title])
        return target, before, after
