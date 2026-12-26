"""SQLite persistence for the chat history, with pickle migration and backups.

The application keeps the whole history in memory. This module writes the rows
that changed since the previous save, imports the pickle file used by older
versions, and keeps rotating copies of the database to recover from damage.
"""
import base64
import datetime
import hashlib
import json
import os
import pickle
import re
import shutil
import sqlite3
import tempfile
import threading

SCHEMA_VERSION = 1
SCHEMA = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, data TEXT NOT NULL)",
    "CREATE TABLE workspaces (id TEXT PRIMARY KEY, position INTEGER NOT NULL, data TEXT NOT NULL)",
    "CREATE TABLE folders (id INTEGER PRIMARY KEY, data TEXT NOT NULL)",
    "CREATE TABLE chats (id INTEGER PRIMARY KEY, data TEXT NOT NULL)",
    "CREATE TABLE messages (chat_id INTEGER NOT NULL, position INTEGER NOT NULL, data TEXT NOT NULL, "
    "PRIMARY KEY (chat_id, position))",
    "CREATE TABLE drafts (chat_id INTEGER PRIMARY KEY, data TEXT NOT NULL)",
)
META_KEYS = ("active_workspace_id", "next_chat_id", "next_folder_id")

BACKUP_INTERVAL = datetime.timedelta(days=1)
BACKUP_COUNT = 7
BACKUP_TIME_FORMAT = "%Y%m%d-%H%M%S"
BACKUP_PATTERN = re.compile(r"chats-(\d{8}-\d{6})\.sqlite3")

TYPE_KEY = "__type__"
SEQUENCE_TYPES = {"tuple": tuple, "set": set, "frozenset": frozenset}
BINARY_TYPES = {"bytes": bytes, "bytearray": bytearray}


class DamagedDatabaseError(Exception):
    """The database file exists but its content cannot be read."""


def _to_json_value(value):
    """Tag what JSON would lose: bytes, tuples, sets and non-string dict keys."""
    if value is None or type(value) in (str, int, float, bool):
        return value
    if isinstance(value, dict):
        if TYPE_KEY not in value and all(type(key) is str for key in value):
            return {key: _to_json_value(item) for key, item in value.items()}
        return {TYPE_KEY: "dict", "items": [
            [_to_json_value(key), _to_json_value(item)] for key, item in value.items()
        ]}
    if isinstance(value, list):
        return [_to_json_value(item) for item in value]
    for name, kind in SEQUENCE_TYPES.items():
        if isinstance(value, kind):
            items = value if kind is tuple else sorted(value, key=repr)
            return {TYPE_KEY: name, "items": [_to_json_value(item) for item in items]}
    for name, kind in BINARY_TYPES.items():
        if isinstance(value, kind):
            return {TYPE_KEY: name, "data": base64.b64encode(value).decode("ascii")}
    # Subclasses such as enum members are stored as their plain value.
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        return int.__int__(value)
    if isinstance(value, float):
        return float.__float__(value)
    print(f"Chat history: storing unsupported {type(value).__name__} value as text")
    return str(value)


def _from_json_object(value):
    name = value.get(TYPE_KEY)
    if name is None:
        return value
    if name == "dict":
        return {key: item for key, item in value["items"]}
    if name in SEQUENCE_TYPES:
        return SEQUENCE_TYPES[name](value["items"])
    if name in BINARY_TYPES:
        return BINARY_TYPES[name](base64.b64decode(value["data"]))
    raise ValueError(f"Unknown value type in chat history: {name}")


def encode(value) -> str:
    value = _to_json_value(value)
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # Command output may contain lone surrogates, which SQLite rejects.
        text = json.dumps(value, separators=(",", ":"))
    return text


def decode(text: str):
    return json.loads(text, object_hook=_from_json_object)


def _digest(data) -> bytes:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.blake2b(data, digest_size=16).digest()


def _is_damage(error: sqlite3.Error) -> bool:
    # Locked, unreadable or full disks also raise DatabaseError subclasses, but
    # they must never cause a healthy database to be replaced.
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _read_state(conn) -> dict | None:
    """Return the stored history, or None when the schema was never created."""
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            return None
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"The chat history was saved by a newer version of Newelle (format {version})."
            )
        check = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        if check != "ok":
            raise DamagedDatabaseError(check)
        state = {key: decode(data) for key, data in conn.execute("SELECT key, data FROM meta")}
        state["workspaces"] = {
            key: decode(data)
            for key, data in conn.execute("SELECT id, data FROM workspaces ORDER BY position")
        }
        for table, key in (("folders", "id"), ("chats", "id"), ("drafts", "chat_id")):
            state[table] = {
                row_id: decode(data)
                for row_id, data in conn.execute(f"SELECT {key}, data FROM {table} ORDER BY {key}")
            }
        for chat in state["chats"].values():
            chat["chat"] = []
        for chat_id, data in conn.execute("SELECT chat_id, data FROM messages ORDER BY chat_id, position"):
            state["chats"][chat_id]["chat"].append(decode(data))
        return state
    except sqlite3.DatabaseError as error:
        if _is_damage(error):
            raise DamagedDatabaseError(str(error)) from error
        raise
    except (ValueError, KeyError, TypeError) as error:
        raise DamagedDatabaseError(str(error)) from error


def normalize_legacy(raw) -> dict:
    """Bring any pickled history layout to the current one."""
    if isinstance(raw, dict) and "chats" in raw:
        return raw
    # The first versions stored a plain list of chats.
    return {"chats": dict(enumerate(raw))}


class ChatStore:
    """Loads and saves the history. Safe to use from any thread."""

    def __init__(self, path: str, backup_dir: str, legacy_path: str | None = None):
        self.path = path
        self.backup_dir = backup_dir
        self.legacy_path = legacy_path
        # Set by load() when the database could not be used:
        # {"backup": datetime | None, "legacy": bool, "damaged": path | None}
        self.recovery = None
        self._lock = threading.Lock()
        self._backup_lock = threading.Lock()
        self._conn = None
        self._data_version = None
        # Digests of the stored rows, so that a save only writes differences.
        self._rows = {}
        # Digests of pickled chats, so that unchanged chats are not encoded.
        self._snapshots = {}

    # -- Loading ------------------------------------------------------------

    def load(self) -> dict | None:
        """Return the history, or None when there is nothing to load."""
        with self._lock:
            damaged = None
            state = None
            if os.path.exists(self.path):
                try:
                    state = _read_state(self._connection())
                except DamagedDatabaseError as error:
                    print(f"The chat history database is damaged: {error}")
                    damaged = self._set_aside_damaged()
            if state is None:
                state = self._restore_newest_backup(damaged)
            if state is None and damaged is not None:
                self.recovery = {"backup": None, "legacy": False, "damaged": damaged}
        if state is None and self.legacy_path and os.path.exists(self.legacy_path):
            state = self._migrate_legacy()
            if self.recovery is not None:
                self.recovery["legacy"] = True
        if state is not None:
            self.backup_if_due()
        return state

    def _migrate_legacy(self) -> dict:
        """Import the pickled history. The original file is left untouched."""
        with open(self.legacy_path, "rb") as file:
            state = normalize_legacy(pickle.load(file))
        self.save(self.snapshot(state))
        print(f"Migrated {len(state['chats'])} chats from {self.legacy_path} to {self.path}")
        return state

    def _set_aside_damaged(self) -> str:
        self._disconnect()
        stamp = datetime.datetime.now().strftime(BACKUP_TIME_FORMAT)
        damaged = f"{self.path}.damaged-{stamp}"
        os.replace(self.path, damaged)
        self._move_journal(damaged)
        return damaged

    def _move_journal(self, target: str | None = None):
        # A journal belongs to the file it was written for: SQLite would apply
        # it to whatever database is later placed at the same path.
        journal = self.path + "-journal"
        if not os.path.exists(journal):
            return
        if target is None:
            os.unlink(journal)
        else:
            os.replace(journal, target + "-journal")

    def _restore_newest_backup(self, damaged: str | None) -> dict | None:
        for created, backup in self.list_backups():
            temporary = self.path + ".restore"
            try:
                shutil.copyfile(backup, temporary)
                os.chmod(temporary, 0o600)
                conn = sqlite3.connect(temporary)
                try:
                    state = _read_state(conn)
                finally:
                    conn.close()
                if state is None:
                    raise DamagedDatabaseError("the backup is empty")
            except (DamagedDatabaseError, sqlite3.Error, OSError) as error:
                print(f"Skipping unusable chat backup {backup}: {error}")
                if os.path.exists(temporary):
                    os.unlink(temporary)
                continue
            self._disconnect()
            self._move_journal()
            os.replace(temporary, self.path)
            print(f"Restored the chat history from {backup}")
            self.recovery = {"backup": created, "legacy": False, "damaged": damaged}
            return state
        return None

    # -- Saving -------------------------------------------------------------

    @staticmethod
    def snapshot(state: dict) -> dict:
        """Freeze the live history. The caller must hold the lock guarding it.

        Pickle is only an in-memory copy here: it is far faster than a deep
        copy or JSON, which keeps the time other threads are blocked short.
        """
        return {
            "chats": {chat_id: pickle.dumps(chat) for chat_id, chat in state["chats"].items()},
            "other": pickle.dumps({key: value for key, value in state.items() if key != "chats"}),
        }

    def save(self, snapshot: dict):
        """Make the database match ``snapshot`` in one transaction."""
        with self._lock:
            conn = self._connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                    for statement in SCHEMA:
                        conn.execute(statement)
                    # Committed together with the first rows, so an interrupted
                    # migration leaves version 0 and is repeated.
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                data_version = conn.execute("PRAGMA data_version").fetchone()[0]
                if data_version != self._data_version:
                    # First save, or another process wrote to the database.
                    self._rows = self._read_digests(conn)
                    self._snapshots = {}
                rows, snapshots = self._write_changes(conn, snapshot)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            self._data_version = data_version
            self._rows = rows
            self._snapshots = snapshots
        self.backup_if_due()

    def _write_changes(self, conn, snapshot: dict) -> tuple[dict, dict]:
        other = pickle.loads(snapshot["other"])
        rows = {}

        def write(table, columns, entries):
            """Upsert the changed entries, given as {key: values}, and delete missing ones."""
            old = self._rows.get(table, {})
            new = rows[table] = {}
            changed = []
            for key, values in entries.items():
                new[key] = _digest(repr(values[:-1]) + values[-1])
                if old.get(key) != new[key]:
                    changed.append((key, *values))
            marks = ", ".join("?" * len(columns))
            conn.executemany(
                f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) VALUES ({marks})", changed)
            conn.executemany(
                f"DELETE FROM {table} WHERE {columns[0]} = ?", [(key,) for key in old if key not in new])

        write("meta", ("key", "data"), {
            key: (encode(other[key]),) for key in META_KEYS if key in other
        })
        write("workspaces", ("id", "position", "data"), {
            key: (position, encode(value))
            for position, (key, value) in enumerate(other.get("workspaces", {}).items())
        })
        write("folders", ("id", "data"), {
            key: (encode(value),) for key, value in other.get("folders", {}).items()
        })
        write("drafts", ("chat_id", "data"), {
            key: (encode(value),) for key, value in other.get("drafts", {}).items()
        })

        old_chats = self._rows.get("chats", {})
        chats = rows["chats"] = {}
        snapshots = {}
        for chat_id, data in snapshot["chats"].items():
            snapshots[chat_id] = _digest(data)
            old_chat, old_messages = old_chats.get(chat_id, (None, []))
            if self._snapshots.get(chat_id) == snapshots[chat_id]:
                chats[chat_id] = (old_chat, old_messages)
                continue
            chat = pickle.loads(data)
            messages = []
            for position, message in enumerate(chat.pop("chat", [])):
                text = encode(message)
                messages.append(_digest(text))
                if position >= len(old_messages) or old_messages[position] != messages[position]:
                    conn.execute(
                        "INSERT OR REPLACE INTO messages (chat_id, position, data) VALUES (?, ?, ?)",
                        (chat_id, position, text))
            if len(messages) < len(old_messages):
                conn.execute(
                    "DELETE FROM messages WHERE chat_id = ? AND position >= ?", (chat_id, len(messages)))
            text = encode(chat)
            chats[chat_id] = (_digest(text), messages)
            if chats[chat_id][0] != old_chat:
                conn.execute("INSERT OR REPLACE INTO chats (id, data) VALUES (?, ?)", (chat_id, text))
        for chat_id in old_chats.keys() - chats.keys():
            conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
        return rows, snapshots

    @staticmethod
    def _read_digests(conn) -> dict:
        rows = {
            table: {
                key: _digest(repr(tuple(values[:-1])) + values[-1])
                for key, *values in conn.execute(f"SELECT {columns} FROM {table}")
            }
            for table, columns in (
                ("meta", "key, data"), ("workspaces", "id, position, data"),
                ("folders", "id, data"), ("drafts", "chat_id, data"),
            )
        }
        rows["chats"] = {
            chat_id: (_digest(data), []) for chat_id, data in conn.execute("SELECT id, data FROM chats")
        }
        for chat_id, data in conn.execute("SELECT chat_id, data FROM messages ORDER BY chat_id, position"):
            rows["chats"][chat_id][1].append(_digest(data))
        return rows

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            # SQLite would create the file readable by other users.
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
            conn = sqlite3.connect(self.path, timeout=10, isolation_level=None, check_same_thread=False)
            # Do not leave the text of deleted chats in unused pages.
            conn.execute("PRAGMA secure_delete = ON")
            self._conn = conn
            self._data_version = None
        return self._conn

    def _disconnect(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def close(self):
        with self._lock:
            self._disconnect()

    # -- Backups ------------------------------------------------------------

    def list_backups(self) -> list[tuple[datetime.datetime, str]]:
        """Return (creation time, path) of every backup, newest first."""
        backups = []
        try:
            names = os.listdir(self.backup_dir)
        except FileNotFoundError:
            return []
        for name in names:
            match = BACKUP_PATTERN.fullmatch(name)
            if match:
                try:
                    created = datetime.datetime.strptime(match[1], BACKUP_TIME_FORMAT)
                except ValueError:
                    continue
                backups.append((
                    created.replace(tzinfo=datetime.timezone.utc), os.path.join(self.backup_dir, name)))
        return sorted(backups, reverse=True)

    def _backup_due(self) -> bool:
        newest = next(iter(self.list_backups()), None)
        if newest is None:
            return True
        now = datetime.datetime.now(datetime.timezone.utc)
        # A backup from the future means the clock changed; do not wait for it.
        if datetime.timedelta(0) <= now - newest[0] < BACKUP_INTERVAL:
            return False
        return os.path.getmtime(self.path) >= newest[0].timestamp()

    def backup_if_due(self):
        """Copy the database in the background if it changed since the last daily backup."""
        try:
            if self._backup_due():
                # Not a daemon, so that quitting does not interrupt the copy.
                threading.Thread(target=self._run_backup, name="chat-backup").start()
        except (OSError, RuntimeError) as error:
            # Threads cannot be started while the interpreter is exiting. The
            # backup is then made at the next start.
            print(f"Chat backup postponed: {error}")

    def _run_backup(self):
        if not self._backup_lock.acquire(blocking=False):
            return
        try:
            if self._backup_due():
                self.backup()
        except Exception as error:
            print(f"Error backing up chats: {error}")
        finally:
            self._backup_lock.release()

    def backup(self) -> str:
        """Create a verified backup now and delete the oldest ones."""
        os.makedirs(self.backup_dir, mode=0o700, exist_ok=True)
        created = datetime.datetime.now(datetime.timezone.utc).strftime(BACKUP_TIME_FORMAT)
        target = os.path.join(self.backup_dir, f"chats-{created}.sqlite3")
        for name in os.listdir(self.backup_dir):
            if name.startswith(".chats-") and name.endswith(".tmp"):
                os.unlink(os.path.join(self.backup_dir, name))
        descriptor, temporary = tempfile.mkstemp(prefix=".chats-", suffix=".tmp", dir=self.backup_dir)
        os.close(descriptor)
        try:
            source = sqlite3.connect(self.path, timeout=10)
            copy = sqlite3.connect(temporary)
            try:
                source.backup(copy)
                # Rotating in a damaged copy would eventually push out every good one.
                check = copy.execute("PRAGMA quick_check(1)").fetchone()[0]
                if check != "ok":
                    raise DamagedDatabaseError(check)
            finally:
                copy.close()
                source.close()
            os.replace(temporary, target)
        except BaseException:
            os.unlink(temporary)
            raise
        for _created, path in self.list_backups()[BACKUP_COUNT:]:
            os.unlink(path)
        return target
