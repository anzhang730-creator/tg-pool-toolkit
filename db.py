from __future__ import annotations

import hashlib
import secrets
import sqlite3
import string
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

_Row = dict[str, Any]
_STATES = ("fresh", "warming", "ready", "sold", "dead")
_NEXT_STATE = {"fresh": "warming", "warming": "ready", "ready": "sold"}
_ACCOUNT_FIELDS = frozenset({
    "country", "session_hex", "twofa", "tdata_path", "device", "tg_id",
    "created_at", "ready_at", "sold_at", "cost", "price", "proxy", "last_error",
})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT UNIQUE,
    country TEXT,
    session_hex TEXT,
    twofa TEXT,
    tdata_path TEXT,
    device TEXT,
    tg_id INTEGER,
    state TEXT DEFAULT 'fresh',
    created_at INTEGER,
    ready_at INTEGER,
    sold_at INTEGER,
    cost REAL,
    price REAL,
    proxy TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT,
    country TEXT,
    proxy TEXT,
    result TEXT,
    reason TEXT,
    ts INTEGER
);
CREATE TABLE IF NOT EXISTS proxies (
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    user TEXT,
    pwd TEXT,
    country TEXT,
    scheme TEXT DEFAULT 'socks5',
    last_used INTEGER,
    fail_count INTEGER DEFAULT 0,
    alive INTEGER DEFAULT 1,
    PRIMARY KEY (host, port)
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    goods_id INTEGER,
    account_id INTEGER,
    pay_state TEXT,
    buyer_contact TEXT,
    deliver_text TEXT,
    created_at INTEGER,
    delivered_at INTEGER
);
CREATE TABLE IF NOT EXISTS stock_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goods_id INTEGER UNIQUE,
    name TEXT,
    min_age_hours INTEGER,
    price REAL
);
CREATE TABLE IF NOT EXISTS _issued_2fa (
    digest BLOB PRIMARY KEY
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_accounts_stock ON accounts(state, created_at, id);
CREATE INDEX IF NOT EXISTS idx_accounts_twofa ON accounts(twofa);
CREATE INDEX IF NOT EXISTS idx_attempts_usage ON attempts(ts, proxy);
CREATE INDEX IF NOT EXISTS idx_attempts_health ON attempts(ts, country, result);
CREATE INDEX IF NOT EXISTS idx_proxies_country ON proxies(country, host);
CREATE INDEX IF NOT EXISTS idx_orders_recent ON orders(created_at DESC, id DESC);
"""


class DB:
    @property
    def path(self) -> str:
        return self._path

    def __init__(self, path: str) -> None:
        if not path or path == ":memory:":
            raise ValueError("WAL 和逐操作连接需要持久化数据库文件路径")
        self._path = path

        # 多个进程可能同时打开新库；切换 WAL 遇到锁竞争时有界重试。
        for attempt in range(4):
            try:
                with self._connection() as conn:
                    mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                    if mode.lower() != "wal":
                        raise RuntimeError(f"无法启用 WAL：{mode}")
                    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
                break
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if attempt == 3 or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                time.sleep(0.05 * (2 ** attempt))

        self._migrate_proxies()
        self._ensure_proxy_scheme()

    def _ensure_proxy_scheme(self) -> None:
        """proxies 表早期没有 scheme 列, 本地 http 池会被当成 socks5 打错协议。"""
        with self._connection(immediate=True) as conn:
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(proxies)")}
            if "scheme" not in cols:
                conn.execute(
                    "ALTER TABLE proxies ADD COLUMN scheme TEXT DEFAULT 'socks5'"
                )

    def _migrate_proxies(self) -> None:
        """老库的 proxies 以 host 单列为主键, 本地 socks 池多端口会互相覆盖; 升级为 (host, port)。"""
        with self._connection(immediate=True) as conn:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='proxies'"
            ).fetchone()
            if row is None:
                return
            ddl = (row["sql"] or "").lower()
            if "primary key (host, port)" in ddl or "primary key(host, port)" in ddl:
                return
            conn.execute("ALTER TABLE proxies RENAME TO proxies_old")
            conn.execute(
                """
                CREATE TABLE proxies (
                    host TEXT NOT NULL, port INTEGER NOT NULL, user TEXT, pwd TEXT,
                    country TEXT, last_used INTEGER, fail_count INTEGER DEFAULT 0,
                    alive INTEGER DEFAULT 1, PRIMARY KEY (host, port)
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO proxies
                    (host, port, user, pwd, country, last_used, fail_count, alive)
                SELECT host, COALESCE(port, 0), user, pwd, country,
                       last_used, fail_count, alive
                FROM proxies_old
                """
            )
            conn.execute("DROP TABLE proxies_old")

    @contextmanager
    def _connection(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        # 连接不跨线程共享；timeout 让 SQLite 等待短暂的写锁竞争。
        conn = sqlite3.connect(self._path, timeout=5.0, autocommit=True)
        conn.row_factory = sqlite3.Row
        try:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if immediate:
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _check_state(state: str) -> None:
        if state not in _STATES:
            raise ValueError(f"未知账号状态：{state!r}")

    @staticmethod
    def _check_transition(old: str, new: str) -> None:
        if new not in (old, "dead", _NEXT_STATE.get(old)):
            raise ValueError(f"不允许的账号状态转换：{old!r} -> {new!r}")

    def add_attempt(
        self, phone: str, country: str, proxy: str, result: str, reason: str | None
    ) -> int:
        with self._connection() as conn:
            row = conn.execute(
                """
                INSERT INTO attempts (phone, country, proxy, result, reason, ts)
                VALUES (?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (phone, country, proxy, result, reason, int(time.time())),
            ).fetchall()[0]
            return row["id"]

    def save_account(
        self,
        phone: str,
        session_hex: str,
        device_json: str,
        country: str,
        state: str = "fresh",
        twofa: str | None = None,
        cost: float = 0.0,
        proxy: str = "",
    ) -> int:
        self._check_state(state)
        with self._connection(immediate=True) as conn:
            old = conn.execute(
                "SELECT id, state, ready_at, sold_at FROM accounts WHERE phone = ?",
                (phone,),
            ).fetchone()
            now = int(time.time())
            if old is None:
                row = conn.execute(
                    """
                    INSERT INTO accounts
                        (phone, session_hex, device, country, state, twofa, cost,
                         proxy, created_at, ready_at, sold_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    RETURNING id
                    """,
                    (phone, session_hex, device_json, country, state, twofa, cost,
                     proxy, now, now if state == "ready" else None,
                     now if state == "sold" else None),
                ).fetchall()[0]
                return row["id"]

            # 重复保存不重置入库时间，也不允许把已出库账号放回库存。
            self._check_transition(old["state"], state)
            ready_at, sold_at = old["ready_at"], old["sold_at"]
            if old["state"] != state:
                if state == "ready":
                    ready_at = now
                elif state == "sold":
                    sold_at = now
            conn.execute(
                """
                UPDATE accounts
                SET session_hex = ?, device = ?, country = ?, state = ?,
                    twofa = COALESCE(?, twofa), cost = ?, proxy = ?,
                    ready_at = ?, sold_at = ?
                WHERE id = ?
                """,
                (session_hex, device_json, country, state, twofa, cost,
                 proxy, ready_at, sold_at, old["id"]),
            )
            return old["id"]

    def get_account(self, phone: str) -> _Row | None:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE phone = ?", (phone,)).fetchone()
            return dict(row) if row is not None else None

    def get_account_by_id(self, aid: int) -> _Row | None:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (aid,)).fetchone()
            return dict(row) if row is not None else None

    def set_state(self, phone: str, state: str, **kw: Any) -> None:
        self._check_state(state)
        unknown = kw.keys() - _ACCOUNT_FIELDS
        if unknown:
            raise ValueError(f"不允许更新的账号字段：{', '.join(sorted(unknown))}")

        with self._connection(immediate=True) as conn:
            row = conn.execute(
                "SELECT state FROM accounts WHERE phone = ?", (phone,)
            ).fetchone()
            if row is None:
                raise KeyError(phone)
            self._check_transition(row["state"], state)
            if row["state"] != state:
                if state == "ready":
                    kw.setdefault("ready_at", int(time.time()))
                elif state == "sold":
                    kw.setdefault("sold_at", int(time.time()))

            # SQL 列名只取固定白名单；字段值全部绑定参数。
            assignments = ", ".join(["state = ?"] + [f"{column} = ?" for column in kw])
            conn.execute(
                f"UPDATE accounts SET {assignments} WHERE phone = ?",
                (state, *kw.values(), phone),
            )

    def lease_ready(self, goods_id: int) -> _Row | None:
        with self._connection(immediate=True) as conn:
            now = int(time.time())
            # 先拿写锁再挑号，避免两个连接选中同一条库存；优先出库最早入库的账号。
            row = conn.execute(
                """
                SELECT a.id, g.price
                FROM stock_groups AS g
                JOIN accounts AS a
                  ON a.state = ?
                 AND a.created_at <= ? - g.min_age_hours * ?
                WHERE g.goods_id = ?
                ORDER BY a.created_at, a.id
                LIMIT 1
                """,
                ("ready", now, 3600, goods_id),
            ).fetchone()
            if row is None:
                return None
            sold = conn.execute(
                """
                UPDATE accounts
                SET state = ?, sold_at = ?, price = ?
                WHERE id = ?
                RETURNING *
                """,
                ("sold", now, row["price"], row["id"]),
            ).fetchall()[0]
            return dict(sold)

    def next_2fa_password(self) -> str:
        alphabet = string.ascii_letters + string.digits
        with self._connection(immediate=True) as conn:
            for _ in range(128):
                password = "TG2FA" + "".join(secrets.choice(alphabet) for _ in range(10))
                digest = hashlib.sha256(password.encode("ascii")).digest()
                # 同一事务检查既有密码并保留摘要，避免并发调用重复发放。
                cursor = conn.execute(
                    """
                    INSERT INTO _issued_2fa (digest)
                    SELECT ?
                    WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE twofa = ?)
                    ON CONFLICT (digest) DO NOTHING
                    """,
                    (digest, password),
                )
                if cursor.rowcount == 1:
                    return password
        raise RuntimeError("生成不重复的 2FA 密码失败")

    def upsert_proxy(
        self, host: str, port: int, user: str, pwd: str, country: str,
        scheme: str = "socks5",
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO proxies (host, port, user, pwd, country, scheme)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (host, port) DO UPDATE SET
                    user = excluded.user,
                    pwd = excluded.pwd,
                    country = excluded.country,
                    scheme = excluded.scheme
                """,
                (host, port, user, pwd, country, (scheme or "socks5").lower()),
            )

    def list_proxies(self, country: str | None = None) -> list[_Row]:
        with self._connection() as conn:
            if country is None:
                rows = conn.execute("SELECT * FROM proxies ORDER BY host").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM proxies WHERE country = ? ORDER BY host", (country,)
                ).fetchall()
            return [dict(row) for row in rows]

    def mark_proxy(self, host: str, ok: bool, port: int | None = None) -> None:
        with self._connection() as conn:
            # 单次失败不判死(链式/住宅代理会偶发超时), 连续 3 次失败才置 dead
            conn.execute(
                """
                UPDATE proxies
                SET last_used = ?,
                    fail_count = CASE WHEN ? THEN 0
                                      ELSE COALESCE(fail_count, 0) + 1 END,
                    alive = CASE WHEN ? THEN 1
                                 WHEN COALESCE(fail_count, 0) + 1 >= 3 THEN 0
                                 ELSE alive END
                WHERE host = ? AND (? IS NULL OR port = ?)
                """,
                (int(time.time()), int(ok), int(ok), host, port, port),
            )

    def drop_dead_proxies(self, failures: int = 3) -> int:
        """同一个 host 下多端口转发很常见(如本地 socks 池), 单向连坐整个 host 会误杀。"""
        with self._connection() as conn:
            rows = conn.execute(
                "UPDATE proxies SET alive = 0 WHERE COALESCE(fail_count, 0) >= ?"
                " AND alive = 1 RETURNING host, port",
                (failures,),
            ).fetchall()
            return len(rows)

    def proxies_used_today(self) -> dict[str, int]:
        now = int(time.time())
        start = now - now % 86_400
        with self._connection() as conn:
            # 限速窗口按 UTC 零点重置；失败尝试也计入用量。
            rows = conn.execute(
                """
                SELECT proxy, COUNT(*) AS uses
                FROM attempts
                WHERE ts >= ? AND ts < ? AND proxy IS NOT NULL AND proxy <> ?
                GROUP BY proxy
                """,
                (start, start + 86_400, ""),
            ).fetchall()
            return {row["proxy"]: row["uses"] for row in rows}

    def counts_by_state(self) -> dict[str, int]:
        counts = dict.fromkeys(_STATES, 0)
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS total FROM accounts GROUP BY state"
            ).fetchall()
            for row in rows:
                if row["state"] in counts:
                    counts[row["state"]] = row["total"]
        return counts

    def health_by_country(self, days: int = 7) -> list[_Row]:
        if days < 1:
            raise ValueError("days 必须为正数")
        now = int(time.time())
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT country, COUNT(*) AS tries,
                       SUM(CASE WHEN result = ? THEN 1 ELSE 0 END) AS ok,
                       AVG(CASE WHEN result = ? THEN 1.0 ELSE 0.0 END) AS rate
                FROM attempts
                WHERE ts >= ? AND ts <= ?
                GROUP BY country
                ORDER BY rate DESC, country
                """,
                ("ok", "ok", now - days * 86_400, now),
            ).fetchall()
            return [dict(row) for row in rows]

    def catalog(self) -> list[_Row]:
        with self._connection() as conn:
            # 库存统计与出库使用相同的状态和入库时长条件。
            rows = conn.execute(
                """
                SELECT g.*,
                       (
                           SELECT COUNT(*)
                           FROM accounts AS a
                           WHERE a.state = ?
                             AND a.created_at <= ? - g.min_age_hours * ?
                       ) AS stock
                FROM stock_groups AS g
                ORDER BY g.goods_id
                """,
                ("ready", int(time.time()), 3600),
            ).fetchall()
            return [dict(row) for row in rows]

    def create_order(
        self, order_id: str, goods_id: int, account_id: int,
        contact: str, deliver_text: str,
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO orders
                    (id, goods_id, account_id, pay_state, buyer_contact,
                     deliver_text, created_at, delivered_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (order_id, goods_id, account_id, "pending", contact,
                 deliver_text, int(time.time()), None),
            )

    def recent_orders(self, n: int = 50) -> list[_Row]:
        if n < 0:
            raise ValueError("n 不能为负数")
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY created_at DESC, id DESC LIMIT ?",
                (n,),
            ).fetchall()
            return [dict(row) for row in rows]

    def ensure_group(self, goods_id: int, name: str, min_age_hours: int, price: float) -> None:
        """卡网商品与本地库存组对齐: goods_id 必须和独角数卡后台的商品 ID 一致。"""
        with self._connection(immediate=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO stock_groups(goods_id, name, min_age_hours, price)"
                " VALUES (?, ?, ?, ?)",
                (goods_id, name, min_age_hours, price),
            )

    def set_archive(self, phone: str, path: str) -> None:
        with self._connection(immediate=True) as conn:
            conn.execute("UPDATE accounts SET tdata_path = ? WHERE phone = ?", (path, phone))

    def promote_fresh(self, hours: int = 6) -> int:
        """注册后满 hours 小时的 fresh 号进入 warming, 养号器只处理 warming 态。"""
        cutoff = int(time.time()) - hours * 3600
        with self._connection(immediate=True) as conn:
            rows = conn.execute(
                "UPDATE accounts SET state = 'warming' WHERE state = 'fresh'"
                " AND created_at > 0 AND created_at <= ? RETURNING id",
                (cutoff,),
            ).fetchall()
            return len(rows)

    def has_order(self, order_id: str) -> bool:
        with self._connection() as conn:
            return conn.execute(
                "SELECT 1 FROM orders WHERE id = ?", (order_id,)
            ).fetchone() is not None

    def make_session_archive(self, phone: str, out_dir: str = "data/dl") -> Path:
        """没走桌面端打包的号: 现场生成只含 session 的 zip, 买家侧用 Telethon 导入。"""
        row = self.get_account(phone)
        if row is None:
            raise KeyError(phone)
        directory = Path(out_dir)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{phone.lstrip('+')}.zip"
        readme = (
            f"phone: {row['phone']}\n"
            f"twofa: {row['twofa'] or ''}\n"
            f"device: {row['device']}\n\n"
            "用法(买家侧):\n"
            "  pip install telethon\n"
            "  from telethon import TelegramClient\n"
            "  from telethon.sessions import StringSession\n"
            "  client = TelegramClient(StringSession(open('session.txt').read().strip()), 6,\n"
            "      'eb06d4abfb49dc3eeb1aeb98ae0f581e')\n"
            "  client.connect()\n"
        )
        with ZipFile(target, "w", ZIP_DEFLATED) as zf:
            zf.writestr("session.txt", row["session_hex"] or "")
            zf.writestr("readme.txt", readme)
        return target.resolve()
