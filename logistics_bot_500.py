#!/usr/bin/env python3
"""
Telegram bot for small logistics / warehouse control.

Features:
- locations: warehouses, cars, shelves, clients
- items: goods with SKU, unit and minimum stock
- inventory: stock per item and location
- moves: transfer goods between locations
- deliveries: open/closed delivery tasks
- CSV export

Install:
    python -m venv .venv
    source .venv/bin/activate
    pip install python-telegram-bot==22.8

Run:
    export TELEGRAM_BOT_TOKEN="TOKEN_FROM_BOTFATHER"
    export LOGISTICS_ADMIN_IDS="123456789"  # optional
    python logistics_bot_500.py
"""

from __future__ import annotations

import csv
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, ApplicationBuilder, CommandHandler, ContextTypes

DB_PATH = Path(os.getenv("LOGISTICS_DB", "logistics.db"))
EXPORT_DIR = Path(os.getenv("LOGISTICS_EXPORT_DIR", "exports"))
APP_NAME = "Logistics Bot"
DATE_FMT = "%Y-%m-%d %H:%M:%S"
MSG_LIMIT = 3900


def now() -> str:
    return datetime.now().strftime(DATE_FMT)


def s(value: Any) -> str:
    return "" if value is None else str(value).strip()


def esc(value: Any) -> str:
    text = s(value)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def qty_text(qty: float, unit: str = "") -> str:
    if float(qty).is_integer():
        raw = str(int(qty))
    else:
        raw = f"{qty:.3f}".rstrip("0").rstrip(".")
    return f"{raw} {unit}".strip()


def parse_qty(raw: str) -> float:
    value = float(s(raw).replace(",", "."))
    if value < 0:
        raise ValueError("negative quantity")
    return value


def args(context: ContextTypes.DEFAULT_TYPE) -> str:
    return " ".join(context.args or []).strip()


def parts(text: str, minimum: int) -> list[str]:
    result = [x.strip() for x in text.split("|")]
    if len(result) < minimum or any(not x for x in result[:minimum]):
        raise ValueError("bad command format")
    return result


def admin_ids() -> set[int]:
    ids: set[int] = set()
    for x in os.getenv("LOGISTICS_ADMIN_IDS", "").split(","):
        x = x.strip()
        if x.isdigit():
            ids.add(int(x))
    return ids


def can_write(update: Update) -> bool:
    ids = admin_ids()
    user = update.effective_user
    return not ids or bool(user and user.id in ids)


def actor(update: Update) -> str:
    user = update.effective_user
    if not user:
        return "unknown"
    return f"{user.username or user.full_name or 'user'}:{user.id}"


async def send(update: Update, text: str) -> None:
    if not update.message:
        return
    text = text or ""
    while len(text) > MSG_LIMIT:
        cut = text.rfind("\n", 0, MSG_LIMIT)
        if cut < 500:
            cut = MSG_LIMIT
        await update.message.reply_text(text[:cut], parse_mode=ParseMode.HTML)
        text = text[cut:].lstrip()
    if text:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)


def write_denied() -> str:
    return "❌ Нет прав записи. Добавь свой Telegram ID в LOGISTICS_ADMIN_IDS."


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init()
        self.seed()

    @contextmanager
    def db(self) -> Iterable[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init(self) -> None:
        with self.db() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS locations(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    address TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS items(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    sku TEXT NOT NULL UNIQUE,
                    unit TEXT NOT NULL DEFAULT 'шт',
                    min_qty REAL NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inventory(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER NOT NULL,
                    location_id INTEGER NOT NULL,
                    qty REAL NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(item_id, location_id),
                    FOREIGN KEY(item_id) REFERENCES items(id) ON DELETE CASCADE,
                    FOREIGN KEY(location_id) REFERENCES locations(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS moves(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER NOT NULL,
                    from_location_id INTEGER,
                    to_location_id INTEGER,
                    qty REAL NOT NULL,
                    note TEXT DEFAULT '',
                    actor TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(item_id) REFERENCES items(id) ON DELETE CASCADE,
                    FOREIGN KEY(from_location_id) REFERENCES locations(id) ON DELETE SET NULL,
                    FOREIGN KEY(to_location_id) REFERENCES locations(id) ON DELETE SET NULL
                );
                CREATE TABLE IF NOT EXISTS deliveries(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'open',
                    origin TEXT DEFAULT '',
                    destination TEXT DEFAULT '',
                    driver TEXT DEFAULT '',
                    vehicle TEXT DEFAULT '',
                    eta TEXT DEFAULT '',
                    note TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    closed_at TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS delivery_lines(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    delivery_id INTEGER NOT NULL,
                    item_id INTEGER NOT NULL,
                    location_id INTEGER,
                    qty REAL NOT NULL,
                    note TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(delivery_id) REFERENCES deliveries(id) ON DELETE CASCADE,
                    FOREIGN KEY(item_id) REFERENCES items(id) ON DELETE CASCADE,
                    FOREIGN KEY(location_id) REFERENCES locations(id) ON DELETE SET NULL
                );
                """
            )

    def seed(self) -> None:
        with self.db() as c:
            n = c.execute("SELECT COUNT(*) n FROM locations").fetchone()["n"]
            if n == 0:
                c.execute("INSERT INTO locations(name,address,created_at) VALUES(?,?,?)", ("Главный склад", "", now()))
            n = c.execute("SELECT COUNT(*) n FROM items").fetchone()["n"]
            if n == 0:
                c.execute(
                    "INSERT INTO items(name,sku,unit,min_qty,created_at) VALUES(?,?,?,?,?)",
                    ("Демо товар", "DEMO-001", "шт", 5, now()),
                )

    def one(self, query: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        with self.db() as c:
            row = c.execute(query, params).fetchone()
            return dict(row) if row else None

    def many(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.db() as c:
            return [dict(r) for r in c.execute(query, params).fetchall()]

    def find_location(self, value: str) -> dict[str, Any] | None:
        value = s(value)
        exact = self.one("SELECT * FROM locations WHERE lower(name)=lower(?)", (value,))
        if exact:
            return exact
        return self.one("SELECT * FROM locations WHERE lower(name) LIKE lower(?) ORDER BY name LIMIT 1", (f"%{value}%",))

    def find_item(self, value: str) -> dict[str, Any] | None:
        value = s(value)
        exact = self.one("SELECT * FROM items WHERE lower(sku)=lower(?)", (value,))
        if exact:
            return exact
        return self.one(
            "SELECT * FROM items WHERE lower(name) LIKE lower(?) OR lower(sku) LIKE lower(?) ORDER BY name LIMIT 1",
            (f"%{value}%", f"%{value}%"),
        )

    def add_location(self, name: str, address: str) -> str:
        try:
            with self.db() as c:
                c.execute("INSERT INTO locations(name,address,created_at) VALUES(?,?,?)", (s(name), s(address), now()))
            return f"✅ Локация добавлена: {name}"
        except sqlite3.IntegrityError:
            return f"❌ Локация уже есть: {name}"

    def add_item(self, name: str, sku: str, unit: str, min_qty: float) -> str:
        try:
            with self.db() as c:
                c.execute(
                    "INSERT INTO items(name,sku,unit,min_qty,created_at) VALUES(?,?,?,?,?)",
                    (s(name), s(sku).upper(), s(unit) or "шт", min_qty, now()),
                )
            return f"✅ Товар добавлен: {name} / {sku.upper()}"
        except sqlite3.IntegrityError:
            return f"❌ SKU уже есть: {sku}"

    def stock_row(self, c: sqlite3.Connection, item_id: int, loc_id: int) -> sqlite3.Row | None:
        return c.execute("SELECT * FROM inventory WHERE item_id=? AND location_id=?", (item_id, loc_id)).fetchone()

    def change_stock(self, c: sqlite3.Connection, item_id: int, loc_id: int, delta: float) -> None:
        row = self.stock_row(c, item_id, loc_id)
        if row:
            new_qty = row["qty"] + delta
            if new_qty < -0.000001:
                raise ValueError("not enough stock")
            c.execute("UPDATE inventory SET qty=?,updated_at=? WHERE id=?", (new_qty, now(), row["id"]))
        else:
            if delta < -0.000001:
                raise ValueError("not enough stock")
            c.execute("INSERT INTO inventory(item_id,location_id,qty,updated_at) VALUES(?,?,?,?)", (item_id, loc_id, delta, now()))

    def set_stock(self, sku: str, location: str, qty: float, user: str) -> str:
        item = self.find_item(sku)
        loc = self.find_location(location)
        if not item:
            return f"❌ Товар не найден: {sku}"
        if not loc:
            return f"❌ Локация не найдена: {location}"
        with self.db() as c:
            old = self.stock_row(c, item["id"], loc["id"])
            old_qty = old["qty"] if old else 0
            c.execute(
                """
                INSERT INTO inventory(item_id,location_id,qty,updated_at) VALUES(?,?,?,?)
                ON CONFLICT(item_id,location_id) DO UPDATE SET qty=excluded.qty,updated_at=excluded.updated_at
                """,
                (item["id"], loc["id"], qty, now()),
            )
            c.execute(
                "INSERT INTO moves(item_id,from_location_id,to_location_id,qty,note,actor,created_at) VALUES(?,NULL,?,?,?,?,?)",
                (item["id"], loc["id"], qty - old_qty, "manual setstock", user, now()),
            )
        return f"✅ Остаток: {item['sku']} @ {loc['name']} = {qty_text(qty, item['unit'])}"

    def move(self, sku: str, src: str, dst: str, qty: float, note: str, user: str) -> str:
        item = self.find_item(sku)
        a = self.find_location(src)
        b = self.find_location(dst)
        if not item:
            return f"❌ Товар не найден: {sku}"
        if not a:
            return f"❌ Откуда не найдено: {src}"
        if not b:
            return f"❌ Куда не найдено: {dst}"
        if a["id"] == b["id"]:
            return "❌ Нельзя перемещать товар в ту же локацию"
        try:
            with self.db() as c:
                self.change_stock(c, item["id"], a["id"], -qty)
                self.change_stock(c, item["id"], b["id"], qty)
                c.execute(
                    "INSERT INTO moves(item_id,from_location_id,to_location_id,qty,note,actor,created_at) VALUES(?,?,?,?,?,?,?)",
                    (item["id"], a["id"], b["id"], qty, note, user, now()),
                )
            return f"✅ Перемещено: {item['sku']} {qty_text(qty,item['unit'])}: {a['name']} → {b['name']}"
        except ValueError:
            return f"❌ Недостаточно товара {item['sku']} на {a['name']}"

    def list_stock(self, query: str = "") -> list[dict[str, Any]]:
        params: tuple[Any, ...] = ()
        where = ""
        if query:
            where = "WHERE lower(i.name) LIKE lower(?) OR lower(i.sku) LIKE lower(?) OR lower(l.name) LIKE lower(?)"
            like = f"%{query}%"
            params = (like, like, like)
        return self.many(
            f"""
            SELECT i.sku,i.name item_name,i.unit,i.min_qty,l.name location_name,inv.qty,inv.updated_at
            FROM inventory inv
            JOIN items i ON i.id=inv.item_id
            JOIN locations l ON l.id=inv.location_id
            {where}
            ORDER BY i.name,l.name
            LIMIT 200
            """,
            params,
        )

    def where_item(self, sku: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        item = self.find_item(sku)
        if not item:
            return None, []
        rows = self.many(
            """
            SELECT l.name location_name,l.address,inv.qty,inv.updated_at
            FROM inventory inv JOIN locations l ON l.id=inv.location_id
            WHERE inv.item_id=? AND inv.qty>0 ORDER BY inv.qty DESC,l.name
            """,
            (item["id"],),
        )
        return item, rows

    def low_stock(self) -> list[dict[str, Any]]:
        return self.many(
            """
            SELECT i.sku,i.name,i.unit,i.min_qty,COALESCE(SUM(inv.qty),0) total_qty
            FROM items i LEFT JOIN inventory inv ON inv.item_id=i.id
            GROUP BY i.id HAVING total_qty<=i.min_qty ORDER BY total_qty ASC,i.name
            """
        )

    def history(self, sku: str = "", limit: int = 50) -> list[dict[str, Any]]:
        if sku:
            item = self.find_item(sku)
            if not item:
                return []
            return self.many(
                """
                SELECT m.created_at,i.sku,i.unit,fl.name from_name,tl.name to_name,m.qty,m.note,m.actor
                FROM moves m JOIN items i ON i.id=m.item_id
                LEFT JOIN locations fl ON fl.id=m.from_location_id
                LEFT JOIN locations tl ON tl.id=m.to_location_id
                WHERE i.id=? ORDER BY m.id DESC LIMIT ?
                """,
                (item["id"], limit),
            )
        return self.many(
            """
            SELECT m.created_at,i.sku,i.unit,fl.name from_name,tl.name to_name,m.qty,m.note,m.actor
            FROM moves m JOIN items i ON i.id=m.item_id
            LEFT JOIN locations fl ON fl.id=m.from_location_id
            LEFT JOIN locations tl ON tl.id=m.to_location_id
            ORDER BY m.id DESC LIMIT ?
            """,
            (limit,),
        )

    def new_delivery(self, code: str, origin: str, destination: str, driver: str, vehicle: str, eta: str, note: str) -> str:
        try:
            with self.db() as c:
                c.execute(
                    "INSERT INTO deliveries(code,status,origin,destination,driver,vehicle,eta,note,created_at) VALUES(?,'open',?,?,?,?,?,?,?)",
                    (s(code).upper(), s(origin), s(destination), s(driver), s(vehicle), s(eta), s(note), now()),
                )
            return f"✅ Доставка создана: {code.upper()}"
        except sqlite3.IntegrityError:
            return f"❌ Такая доставка уже есть: {code}"

    def delivery(self, code: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM deliveries WHERE upper(code)=upper(?)", (s(code),))

    def deliveries(self, status: str) -> list[dict[str, Any]]:
        status = s(status).lower() or "open"
        if status in {"all", "все"}:
            return self.many("SELECT * FROM deliveries ORDER BY id DESC LIMIT 100")
        if status in {"done", "closed", "закрытые"}:
            status = "closed"
        return self.many("SELECT * FROM deliveries WHERE status=? ORDER BY id DESC LIMIT 100", (status,))

    def add_line(self, code: str, sku: str, location: str, qty: float, note: str) -> str:
        d = self.delivery(code)
        item = self.find_item(sku)
        loc = self.find_location(location)
        if not d:
            return f"❌ Доставка не найдена: {code}"
        if d["status"] != "open":
            return f"❌ Доставка закрыта: {code}"
        if not item:
            return f"❌ Товар не найден: {sku}"
        if not loc:
            return f"❌ Локация не найдена: {location}"
        with self.db() as c:
            c.execute(
                "INSERT INTO delivery_lines(delivery_id,item_id,location_id,qty,note,created_at) VALUES(?,?,?,?,?,?)",
                (d["id"], item["id"], loc["id"], qty, note, now()),
            )
        return f"✅ В доставку {d['code']} добавлено: {item['sku']} {qty_text(qty,item['unit'])}"

    def delivery_lines(self, delivery_id: int) -> list[dict[str, Any]]:
        return self.many(
            """
            SELECT i.sku,i.name item_name,i.unit,l.name location_name,dl.qty,dl.note,dl.created_at
            FROM delivery_lines dl JOIN items i ON i.id=dl.item_id
            LEFT JOIN locations l ON l.id=dl.location_id
            WHERE dl.delivery_id=? ORDER BY dl.id
            """,
            (delivery_id,),
        )

    def close_delivery(self, code: str) -> str:
        d = self.delivery(code)
        if not d:
            return f"❌ Доставка не найдена: {code}"
        if d["status"] == "closed":
            return f"❌ Уже закрыта: {code}"
        with self.db() as c:
            c.execute("UPDATE deliveries SET status='closed',closed_at=? WHERE id=?", (now(), d["id"]))
        return f"✅ Доставка закрыта: {d['code']}"

    def export(self, kind: str) -> Path:
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = EXPORT_DIR / f"{kind}_{stamp}.csv"
        if kind == "stock":
            rows = self.list_stock()
        elif kind == "history":
            rows = self.history(limit=10000)
        else:
            rows = self.deliveries("all")
        fields = list(rows[0].keys()) if rows else ["empty"]
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        return path


STORE = Store(DB_PATH)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send(update, f"<b>{APP_NAME}</b>\nБаза: <code>{esc(DB_PATH)}</code>\nКоманды: <code>/help</code>")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send(
        update,
        """
<b>Логистика / склад</b>

<code>/id</code> — узнать свой Telegram ID
<code>/locations</code> — список локаций
<code>/addloc Название | Адрес</code> — добавить локацию
<code>/items</code> — список товаров
<code>/additem Название | SKU | ед | мин</code> — добавить товар

<code>/stock</code> — остатки
<code>/stock текст</code> — поиск по остаткам
<code>/setstock SKU | Локация | Количество</code> — поставить остаток
<code>/move SKU | Откуда | Куда | Количество | Комментарий</code> — переместить
<code>/where SKU</code> — где лежит товар
<code>/lowstock</code> — ниже минимума
<code>/history SKU</code> — история

<code>/newdelivery D-1 | Откуда | Куда | Водитель | Машина | ETA | Комментарий</code>
<code>/deliveries</code> — открытые доставки
<code>/deliveries all</code> — все доставки
<code>/delivery D-1</code> — карточка доставки
<code>/addline D-1 | SKU | Локация | Количество | Комментарий</code>
<code>/close D-1</code> — закрыть доставку

<code>/export stock</code>, <code>/export history</code>, <code>/export deliveries</code>
""".strip(),
    )


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if user and chat:
        await send(update, f"User ID: <code>{user.id}</code>\nChat ID: <code>{chat.id}</code>")


async def locations(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = STORE.many("SELECT * FROM locations ORDER BY name")
    text = ["<b>Локации</b>"]
    for r in rows:
        addr = f" — {esc(r['address'])}" if r["address"] else ""
        text.append(f" • <b>{esc(r['name'])}</b>{addr}")
    await send(update, "\n".join(text))


async def addloc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_write(update):
        await send(update, write_denied())
        return
    try:
        p = parts(args(context), 1)
        await send(update, esc(STORE.add_location(p[0], p[1] if len(p) > 1 else "")))
    except ValueError:
        await send(update, "Формат: <code>/addloc Название | Адрес</code>")


async def items(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = args(context)
    if q:
        like = f"%{q}%"
        rows = STORE.many("SELECT * FROM items WHERE lower(name) LIKE lower(?) OR lower(sku) LIKE lower(?) ORDER BY name", (like, like))
    else:
        rows = STORE.many("SELECT * FROM items ORDER BY name LIMIT 100")
    if not rows:
        await send(update, "Товаров не найдено.")
        return
    text = ["<b>Товары</b>"]
    for r in rows:
        text.append(f" • <code>{esc(r['sku'])}</code> — {esc(r['name'])}, ед: {esc(r['unit'])}, мин: {qty_text(r['min_qty'], r['unit'])}")
    await send(update, "\n".join(text))


async def additem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_write(update):
        await send(update, write_denied())
        return
    try:
        p = parts(args(context), 2)
        unit = p[2] if len(p) > 2 else "шт"
        min_qty = parse_qty(p[3]) if len(p) > 3 else 0
        await send(update, esc(STORE.add_item(p[0], p[1], unit, min_qty)))
    except ValueError:
        await send(update, "Формат: <code>/additem Название | SKU | ед | минимум</code>")


async def stock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = STORE.list_stock(args(context))
    if not rows:
        await send(update, "Остатков нет. Добавь через <code>/setstock</code>.")
        return
    text = ["<b>Остатки</b>"]
    last = ""
    for r in rows:
        title = f"{r['sku']} — {r['item_name']}"
        if title != last:
            text.append(f"\n<b>{esc(title)}</b>")
            last = title
        warn = " ⚠️" if r["qty"] <= r["min_qty"] else ""
        text.append(f" • {esc(r['location_name'])}: {qty_text(r['qty'], r['unit'])}{warn}")
    await send(update, "\n".join(text))


async def setstock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_write(update):
        await send(update, write_denied())
        return
    try:
        p = parts(args(context), 3)
        await send(update, esc(STORE.set_stock(p[0], p[1], parse_qty(p[2]), actor(update))))
    except ValueError:
        await send(update, "Формат: <code>/setstock SKU | Локация | Количество</code>")


async def move(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_write(update):
        await send(update, write_denied())
        return
    try:
        p = parts(args(context), 4)
        note = p[4] if len(p) > 4 else ""
        await send(update, esc(STORE.move(p[0], p[1], p[2], parse_qty(p[3]), note, actor(update))))
    except ValueError:
        await send(update, "Формат: <code>/move SKU | Откуда | Куда | Количество | Комментарий</code>")


async def where(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    sku = args(context)
    if not sku:
        await send(update, "Формат: <code>/where SKU</code>")
        return
    item, rows = STORE.where_item(sku)
    if not item:
        await send(update, f"❌ Товар не найден: {esc(sku)}")
        return
    text = [f"<b>{esc(item['sku'])} — {esc(item['name'])}</b>"]
    if not rows:
        text.append("Положительных остатков нет.")
    for r in rows:
        addr = f" / {esc(r['address'])}" if r["address"] else ""
        text.append(f" • {esc(r['location_name'])}{addr}: {qty_text(r['qty'], item['unit'])}")
    await send(update, "\n".join(text))


async def lowstock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = STORE.low_stock()
    if not rows:
        await send(update, "Критичных остатков нет.")
        return
    text = ["<b>Ниже минимума</b>"]
    for r in rows:
        text.append(f" • <code>{esc(r['sku'])}</code> — {esc(r['name'])}: {qty_text(r['total_qty'], r['unit'])} / мин {qty_text(r['min_qty'], r['unit'])}")
    await send(update, "\n".join(text))


async def history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = STORE.history(args(context), 60)
    if not rows:
        await send(update, "История не найдена.")
        return
    text = ["<b>История</b>"]
    for r in rows:
        a = r["from_name"] or "коррекция"
        b = r["to_name"] or "—"
        note = f" / {esc(r['note'])}" if r["note"] else ""
        text.append(f" • {esc(r['created_at'])}: <code>{esc(r['sku'])}</code> {qty_text(r['qty'], r['unit'])}: {esc(a)} → {esc(b)}{note}")
    await send(update, "\n".join(text))


async def newdelivery(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_write(update):
        await send(update, write_denied())
        return
    try:
        p = parts(args(context), 3)
        values = p + [""] * (7 - len(p))
        await send(update, esc(STORE.new_delivery(*values[:7])))
    except ValueError:
        await send(update, "Формат: <code>/newdelivery Код | Откуда | Куда | Водитель | Машина | ETA | Комментарий</code>")


async def deliveries(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = STORE.deliveries(args(context) or "open")
    if not rows:
        await send(update, "Доставок не найдено.")
        return
    text = ["<b>Доставки</b>"]
    for r in rows:
        eta = f" / ETA: {esc(r['eta'])}" if r["eta"] else ""
        text.append(f" • <code>{esc(r['code'])}</code> [{esc(r['status'])}] {esc(r['origin'])} → {esc(r['destination'])}{eta}")
    await send(update, "\n".join(text))


async def delivery(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    code = args(context)
    d = STORE.delivery(code)
    if not d:
        await send(update, f"❌ Доставка не найдена: {esc(code)}")
        return
    lines = STORE.delivery_lines(d["id"])
    text = [
        f"<b>Доставка {esc(d['code'])}</b>",
        f"Статус: <code>{esc(d['status'])}</code>",
        f"Маршрут: {esc(d['origin'])} → {esc(d['destination'])}",
        f"Водитель: {esc(d['driver']) or '—'}",
        f"Машина: {esc(d['vehicle']) or '—'}",
        f"ETA: {esc(d['eta']) or '—'}",
        f"Комментарий: {esc(d['note']) or '—'}",
        "",
        "<b>Позиции</b>",
    ]
    if not lines:
        text.append("Пока пусто.")
    for x in lines:
        note = f" / {esc(x['note'])}" if x["note"] else ""
        text.append(f" • <code>{esc(x['sku'])}</code> — {esc(x['item_name'])}: {qty_text(x['qty'], x['unit'])} @ {esc(x['location_name'])}{note}")
    await send(update, "\n".join(text))


async def addline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_write(update):
        await send(update, write_denied())
        return
    try:
        p = parts(args(context), 4)
        note = p[4] if len(p) > 4 else ""
        await send(update, esc(STORE.add_line(p[0], p[1], p[2], parse_qty(p[3]), note)))
    except ValueError:
        await send(update, "Формат: <code>/addline D-1 | SKU | Локация | Количество | Комментарий</code>")


async def close(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_write(update):
        await send(update, write_denied())
        return
    code = args(context)
    if not code:
        await send(update, "Формат: <code>/close D-1</code>")
        return
    await send(update, esc(STORE.close_delivery(code)))


async def export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_write(update):
        await send(update, write_denied())
        return
    kind = (args(context) or "stock").lower()
    if kind not in {"stock", "history", "deliveries"}:
        await send(update, "Формат: <code>/export stock</code>, <code>/export history</code>, <code>/export deliveries</code>")
        return
    path = STORE.export(kind)
    if update.message:
        await update.message.reply_document(document=path.open("rb"), filename=path.name, caption=f"CSV: {kind}")


def app(token: str) -> Application:
    a = ApplicationBuilder().token(token).build()
    commands = {
        "start": start,
        "help": help_cmd,
        "id": my_id,
        "locations": locations,
        "addloc": addloc,
        "items": items,
        "additem": additem,
        "stock": stock,
        "setstock": setstock,
        "move": move,
        "where": where,
        "lowstock": lowstock,
        "history": history,
        "newdelivery": newdelivery,
        "deliveries": deliveries,
        "delivery": delivery,
        "addline": addline,
        "close": close,
        "export": export,
    }
    for name, func in commands.items():
        a.add_handler(CommandHandler(name, func))
    return a


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("ERROR: set TELEGRAM_BOT_TOKEN", file=sys.stderr)
        print("Example: export TELEGRAM_BOT_TOKEN='123:ABC'", file=sys.stderr)
        sys.exit(1)
    print(f"{APP_NAME} started")
    print(f"DB: {DB_PATH.resolve()}")
    print("Write access:", "all users" if not admin_ids() else sorted(admin_ids()))
    app(token).run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
