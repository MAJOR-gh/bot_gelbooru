"""Строгий анти-повтор: ранжирование и долговечная история в SQLite.

Область истории — Discord-канал, а не запрос. Старые записи не вытесняются.
Резервирование перед отправкой атомарно; при неясном исходе отправки резерв
остаётся, чтобы повторный запрос не отправил потенциально доставленный файл.
"""
import json
import logging
import os
import sqlite3
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from content_filter import focus_tier

logger = logging.getLogger('gelbooru_bot.selection')
LEGACY_SCOPE = '__legacy_all_channels__'


@dataclass(frozen=True)
class HistoryView:
    """Ссылка на историю для read-only SQL — без копирования всего канала на каждый поиск."""
    uri: str
    scope: str
    legacy_scope: str = LEGACY_SCOPE


def post_score(post: dict) -> int:
    try:
        return int(post.get('score') or 0)
    except (TypeError, ValueError):
        return 0


def post_uid(post: dict) -> str:
    uid = post.get('_uid')
    if uid:
        return str(uid)
    md5 = str(post.get('md5') or '').lower()
    return md5 or f"{post.get('_site')}:{post.get('id')}"


def post_uids(post: dict) -> set[str]:
    """MD5 + id источника: смена метаданных не делает тот же пост новым."""
    ids = {post_uid(post)}
    if post.get('_legacy_uid'):
        ids.add(str(post['_legacy_uid']))
    if post.get('_site') and post.get('id') is not None:
        ids.add(f"{post['_site']}:{post['id']}")
    return ids


def channel_scope(interaction) -> str:
    channel_id = getattr(interaction, 'channel_id', None)
    if channel_id is None:
        channel_id = getattr(getattr(interaction, 'channel', None), 'id', None)
    if channel_id is None:
        raise ValueError('Нет Discord channel_id: отправка без области истории запрещена')
    return f"discord:{getattr(interaction, 'guild_id', None) or 'dm'}:{channel_id}"


def order_candidates(strict: list[dict], recent: Iterable[str],
                     groups: set[str] | None = None,
                     broad: list[dict] = ()) -> list[dict]:
    """Только непоказанные. Исчерпание выдачи НИКОГДА не разрешает повтор."""
    seen = set(recent)
    added: set[str] = set()

    def fresh(posts):
        result = []
        for post in sorted(posts, key=lambda p: (focus_tier(p, groups), post_score(p)),
                           reverse=True):
            ids = post_uids(post)
            if ids.isdisjoint(seen) and ids.isdisjoint(added):
                result.append(post)
                added.update(ids)
        return result

    return fresh(strict) + fresh(broad)


class ShownMemory:
    """Долговечный журнал sent/pending; SQLite — единственный источник истины.

    Короткие транзакции не пересекают await. WAL + synchronous=FULL сохраняют
    резерв ДО отправки. После crash pending не снимается автоматически: это
    намеренный fail-closed режим (лучше пропуск, чем дубль).
    """

    def __init__(self, path: str, legacy_path: str | None = None):
        self.path = path
        self.legacy_path = legacy_path
        self._db: sqlite3.Connection | None = None

    def load(self) -> None:
        self._connection()

    def _connection(self) -> sqlite3.Connection:
        if self._db is not None:
            return self._db
        if self.path != ':memory:':
            os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS shown (
                    scope TEXT NOT NULL, uid TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','sent','blocked')),
                    token TEXT, created REAL NOT NULL,
                    PRIMARY KEY(scope,uid)
                );
                CREATE INDEX IF NOT EXISTS shown_token ON shown(token);
                CREATE TABLE IF NOT EXISTS failed (
                    scope TEXT NOT NULL, uid TEXT NOT NULL, retry_at REAL NOT NULL,
                    PRIMARY KEY(scope,uid)
                );
                CREATE TABLE IF NOT EXISTS visual_history (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, token TEXT,
                    signature TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS visual_scope ON visual_history(scope);
                CREATE INDEX IF NOT EXISTS visual_token ON visual_history(token);
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT);
            ''')
            if self.legacy_path and not db.execute(
                    "SELECT 1 FROM metadata WHERE key='legacy_imported'").fetchone():
                # В старом JSON нет каналов: его ID запрещаем во всех каналах сразу.
                # Молча выбрасывать историю нельзя.
                if os.path.exists(self.legacy_path):
                    with open(self.legacy_path, encoding='utf-8') as f:
                        data = json.load(f)
                    if not isinstance(data, dict) or any(not isinstance(v, list) for v in data.values()):
                        raise ValueError('Повреждена старая история; автоматический сброс запрещён')
                    uids = {str(uid) for values in data.values() for uid in values}
                    with db:
                        db.executemany('INSERT OR IGNORE INTO shown VALUES (?,?,\'sent\',NULL,?)',
                                       [(LEGACY_SCOPE, uid, time.time()) for uid in uids])
                        db.execute("INSERT INTO metadata VALUES ('legacy_imported','1')")
                    logger.info('Импортировано %s ID из старой истории (общий запрет)', len(uids))
        except BaseException:
            db.close()
            raise
        self._db = db
        return db

    def database_id(self) -> str:
        db = self._connection()
        with db:
            db.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES ('database_id',?)",
                       (uuid.uuid4().hex,))
        return db.execute("SELECT value FROM metadata WHERE key='database_id'").fetchone()[0]

    def history_status(self, scope: str) -> dict:
        """Stable database marker and counters; no paths, credentials or post content."""
        database_id = self.database_id()
        db = self._connection()
        counts = dict(db.execute("SELECT status, COUNT(*) FROM shown WHERE scope=? GROUP BY status",
                                 (scope,)))
        visuals = db.execute("SELECT COUNT(*) FROM visual_history WHERE scope=?", (scope,)).fetchone()[0]
        return {"database_id": database_id, "sent_ids": counts.get("sent", 0),
                "pending_ids": counts.get("pending", 0), "blocked_ids": counts.get("blocked", 0),
                "visuals": visuals}

    def recent(self, scope: str) -> set[str]:
        db = self._connection()
        return {row[0] for row in db.execute('''
            SELECT uid FROM shown WHERE scope IN (?,?)
            UNION SELECT uid FROM failed WHERE scope=? AND retry_at>?
        ''', (scope, LEGACY_SCOPE, scope, time.time()))}

    def _claim(self, scope: str, uids: Iterable[str], token: str) -> bool:
        ids = sorted(set(uids))
        if not ids:
            raise ValueError('Нельзя зарезервировать арт без идентификатора')
        db = self._connection()
        db.execute('BEGIN IMMEDIATE')
        try:
            for uid in ids:
                if db.execute('''SELECT 1 FROM shown WHERE uid=? AND scope IN (?,?)
                                 AND (token IS NULL OR token!=?) LIMIT 1''',
                              (uid, scope, LEGACY_SCOPE, token)).fetchone():
                    db.rollback()
                    return False
                if db.execute('SELECT 1 FROM failed WHERE scope=? AND uid=? AND retry_at>?',
                              (scope, uid, time.time())).fetchone():
                    db.rollback()
                    return False
            db.executemany("INSERT OR IGNORE INTO shown VALUES (?,?,'pending',?,?)",
                           [(scope, uid, token, time.time()) for uid in ids])
            db.commit()
            return True
        except BaseException:
            db.rollback()
            raise

    def search_history(self, scope: str) -> HistoryView | set[str]:
        self._connection()
        if self.path == ':memory:':
            return self.recent(scope)
        return HistoryView(Path(self.path).resolve().as_uri() + '?mode=ro', scope)

    def reserve(self, scope: str, uids: Iterable[str]) -> str | None:
        token = uuid.uuid4().hex
        return token if self._claim(scope, uids, token) else None

    def extend(self, scope: str, token: str, uids: Iterable[str]) -> bool:
        return self._claim(scope, uids, token)

    def claim_visual(self, scope: str, token: str, signatures: list[dict]) -> bool:
        """Atomically compare and reserve, including in-flight sends from other users."""
        from visual_duplicates import similar
        db = self._connection()
        db.execute('BEGIN IMMEDIATE')
        try:
            for encoded, owner in db.execute(
                    'SELECT signature, token FROM visual_history WHERE scope=?', (scope,)):
                if owner != token and any(similar(sig, json.loads(encoded)) for sig in signatures):
                    db.rollback()
                    return False
            db.executemany('INSERT INTO visual_history(scope,token,signature) VALUES (?,?,?)',
                           [(scope, token, json.dumps(sig)) for sig in signatures])
            db.commit()
            return True
        except BaseException:
            db.rollback()
            raise

    def mark_sent(self, token: str) -> None:
        db = self._connection()
        with db:
            db.execute("UPDATE shown SET status='sent',token=NULL WHERE token=?", (token,))
            db.execute("UPDATE visual_history SET token=NULL WHERE token=?", (token,))

    def mark_blocked(self, token: str) -> None:
        """Байты файла уже отправлены/зарезервированы под другим ID — пост не показывать."""
        db = self._connection()
        with db:
            db.execute("UPDATE shown SET status='blocked',token=NULL WHERE token=?", (token,))

    def release(self, token: str) -> None:
        db = self._connection()
        with db:
            db.execute("DELETE FROM shown WHERE token=? AND status='pending'", (token,))
            db.execute("DELETE FROM visual_history WHERE token=?", (token,))

    def failed(self, scope: str, uids: Iterable[str], ttl: float = 300) -> None:
        """Не застреваем на одних и тех же восьми битых/слишком больших файлах."""
        db = self._connection()
        with db:
            db.execute('DELETE FROM failed WHERE retry_at<=?', (time.time(),))
            db.executemany('INSERT OR REPLACE INTO failed VALUES (?,?,?)',
                           [(scope, uid, time.time() + ttl) for uid in set(uids)])

    def remember(self, scope: str, uid: str) -> None:
        self.remember_many(scope, [uid])

    def remember_many(self, scope: str, uids: Iterable[str], *, discord_after: int | None = None) -> int:
        now = time.time()
        db = self._connection()
        with db:
            result = db.executemany("INSERT OR IGNORE INTO shown VALUES (?,?,'sent',NULL,?)",
                                    ((scope, uid, now) for uid in uids))
            if discord_after is not None:
                # Курсор не должен опередить запись ID или откатиться при параллельной сверке.
                db.execute("""INSERT INTO metadata(key,value) VALUES (?,?)
                              ON CONFLICT(key) DO UPDATE SET value=excluded.value
                              WHERE CAST(metadata.value AS INTEGER) < CAST(excluded.value AS INTEGER)""",
                           ("discord_after:" + scope, str(discord_after)))
        return result.rowcount

    def history_checkpoint(self, scope: str) -> int:
        row = self._connection().execute(
            "SELECT value FROM metadata WHERE key=?", ("discord_after:" + scope,)).fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
