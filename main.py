import os
import json
import uuid
import logging
import threading
import functools
import re
import io
import math
import time
import secrets
from datetime import datetime, timezone, timedelta

from flask import Flask, request, send_from_directory, abort, jsonify, Response
import telebot
from telebot import types

from sqlalchemy import (create_engine, Column, Integer, BigInteger, String, Text,
                        Boolean, DateTime, CheckConstraint, LargeBinary, Float, JSON, func, UniqueConstraint)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import declarative_base, sessionmaker, scoped_session

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("street_shop")

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Переменная окружения BOT_TOKEN не задана")

# Render автоматически прокидывает RENDER_EXTERNAL_URL для web-сервисов.
# Можно переопределить вручную через WEBHOOK_URL, если нужно.
BASE_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")

# Telegram-аккаунт администратора (без @) — на него ведёт кнопка «Связаться с администратором».
SHOP_CONTACT = (os.environ.get("SHOP_CONTACT") or "streetshopman").lstrip("@").strip()

# Пароль для входа в админ-панель (/admin). Задаётся в переменных окружения.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")

# Telegram ID администратора(ов). Только этим пользователям бот присылает
# ссылку на админ-панель по команде /start. Можно указать несколько ID
# через запятую: "111111,222222".
ADMIN_CHAT_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_CHAT_ID", "").split(",")
    if x.strip().lstrip("-").isdigit()
}

APP_DIR = os.path.dirname(os.path.abspath(__file__))
PRODUCTS_FILE = os.path.join(APP_DIR, "products.json")
ORDERS_FILE = os.path.join(APP_DIR, "orders.json")
QUESTIONS_FILE = os.path.join(APP_DIR, "questions.json")
PROMOS_FILE = os.path.join(APP_DIR, "promos.json")
UPLOAD_DIR = os.path.join(APP_DIR, "uploads")   # только для разового переноса старых фото в базу

# Доставка и самовывоз
try:
    DELIVERY_FEE = int(os.environ.get("DELIVERY_FEE", "0"))
except ValueError:
    DELIVERY_FEE = 0
# Бесплатная доставка от этой суммы товаров (после промокода, до списания баллов). 0 — отключить.
try:
    FREE_DELIVERY_FROM = int(os.environ.get("FREE_DELIVERY_FROM", "0"))
except ValueError:
    FREE_DELIVERY_FROM = 0


def delivery_fee_for(goods_total):
    """Стоимость доставки: 0 ₽ от FREE_DELIVERY_FROM, иначе DELIVERY_FEE."""
    if FREE_DELIVERY_FROM > 0 and goods_total >= FREE_DELIVERY_FROM:
        return 0
    return DELIVERY_FEE


# Зоны доставки (самовывоза нет)
DELIVERY_ZONES = [
    {"name": "Заволжск", "fee": 0},
    {"name": "Коротиха", "fee": 100},
    {"name": "Заречный", "fee": 150},
]
PICKUP_POINTS = []   # самовывоз отключён
CONTACT_TEXT = f"@{SHOP_CONTACT}"

# Программа лояльности: 1 балл = 1 рубль
def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)

POINT_VALUE = _env_float("POINT_VALUE_RUB", 0.5)             # 1 балл = 0,5 ₽
CASHBACK_PERCENT = _env_float("CASHBACK_PERCENT", 3)        # % кешбэка от суммы, оплаченной рублями
MAX_POINTS_PERCENT = _env_float("MAX_POINTS_PERCENT", 30)   # макс. доля суммы заказа, которую можно оплатить баллами

ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ALLOWED_BADGES = {"hit", "trend", "sale", "instock"}
ALLOWED_PROMO_TYPES = {"percent", "fixed"}

bot = telebot.TeleBot(BOT_TOKEN, threaded=False)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 8 МБ на файл


# =====================================================================
#  ОТЗЫВЫ: база данных, API и модерация в Telegram
# =====================================================================

DATABASE_URL = os.environ.get("DATABASE_URL") or "sqlite:///" + os.path.join(APP_DIR, "shop.db")
if DATABASE_URL.startswith("postgres://"):          # старый формат ссылки
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine = create_engine(
    DATABASE_URL, pool_pre_ping=True, pool_recycle=300,
    json_serializer=lambda o: json.dumps(o, ensure_ascii=False),
)
SessionLocal = scoped_session(sessionmaker(bind=engine, expire_on_commit=False))
Base = declarative_base()


class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (CheckConstraint("rating BETWEEN 1 AND 5", name="ck_reviews_rating"),)

    id          = Column(Integer, primary_key=True)
    telegram_id = Column(BigInteger, nullable=False, index=True)
    author_name = Column(String(64), nullable=False)
    rating      = Column(Integer, nullable=False)
    text        = Column(Text, nullable=False)
    is_approved = Column(Boolean, nullable=False, default=False, index=True)
    created_at  = Column(DateTime(timezone=True), nullable=False,
                         default=lambda: datetime.now(timezone.utc), index=True)

    def to_public(self):
        """Публичный вид: telegram_id наружу не отдаём."""
        created = self.created_at
        if created is not None and created.tzinfo is None:     # SQLite отдаёт без tz
            created = created.replace(tzinfo=timezone.utc)
        return {
            "id": self.id,
            "author_name": self.author_name,
            "rating": self.rating,
            "text": self.text,
            "created_at": created.isoformat() if created else None,
        }

    def to_admin(self):
        """Вид для админ-панели: с ID автора и статусом модерации."""
        d = self.to_public()
        d["telegram_id"] = self.telegram_id
        d["is_approved"] = bool(self.is_approved)
        return d


# ---------------------------------------------------------------------
#  ВСЕ ДАННЫЕ МАГАЗИНА — В БАЗЕ (Neon): товары, заказы, вопросы, промокоды, фото
# ---------------------------------------------------------------------
EXT_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp", ".gif": "image/gif"}
JSONType = JSON().with_variant(JSONB(), "postgresql")


class _DocMixin:
    """Документ с числовым id и JSON-телом — та же структура, что раньше лежала в *.json."""
    id   = Column(Integer, primary_key=True, autoincrement=False)
    data = Column(JSONType, nullable=False)


class Product(_DocMixin, Base):
    __tablename__ = "products"


class Order(_DocMixin, Base):
    __tablename__ = "orders"


class Question(_DocMixin, Base):
    __tablename__ = "questions"


class Promo(_DocMixin, Base):
    __tablename__ = "promos"


class StoredImage(Base):
    """Фото товаров хранятся прямо в базе (bytea) и отдаются по /uploads/<имя>."""
    __tablename__ = "images"
    filename     = Column(String(80), primary_key=True)
    content_type = Column(String(64), nullable=False)
    data         = Column(LargeBinary, nullable=False)
    created_at   = Column(DateTime(timezone=True), nullable=False,
                          default=lambda: datetime.now(timezone.utc))


class Meta(Base):
    __tablename__ = "meta"
    key   = Column(String(64), primary_key=True)
    value = Column(Text)


class LoyaltyUser(Base):
    """Баланс баллов покупателя. 1 балл = 1 рубль."""
    __tablename__ = "loyalty_users"
    id             = Column(Integer, primary_key=True)
    telegram_id    = Column(BigInteger, nullable=False, unique=True, index=True)
    points_balance = Column(Integer, nullable=False, default=0)
    total_spent    = Column(Float, nullable=False, default=0)
    created_at     = Column(DateTime(timezone=True), nullable=False,
                            default=lambda: datetime.now(timezone.utc))


class LoyaltyLog(Base):
    """Журнал движения баллов: заказы (авто) и ручные корректировки из админки."""
    __tablename__ = "loyalty_log"
    id            = Column(Integer, primary_key=True)
    telegram_id   = Column(BigInteger, nullable=False, index=True)
    delta         = Column(Integer, nullable=False)           # + начислено / − списано
    balance_after = Column(Integer, nullable=False)
    kind          = Column(String(16), nullable=False, default="order")   # order | admin
    note          = Column(String(255))
    created_at    = Column(DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))



class Raffle(_DocMixin, Base):
    """Розыгрыш: настройки, призы, победители (JSON-документ, как заказы и промокоды)."""
    __tablename__ = "raffles"


class RaffleTicket(Base):
    """Билет розыгрыша. Номера сквозные в рамках розыгрыша (1, 2, 3…) и не переиспользуются."""
    __tablename__ = "raffle_tickets"
    __table_args__ = (UniqueConstraint("raffle_id", "number", name="uq_raffle_ticket_number"),)
    id          = Column(Integer, primary_key=True)
    raffle_id   = Column(Integer, nullable=False, index=True)
    number      = Column(Integer, nullable=False)
    telegram_id = Column(BigInteger, index=True)            # может быть пустым у ручных билетов
    order_id    = Column(Integer, index=True)               # заказ, за который выдан билет
    source      = Column(String(12), nullable=False, default="order")    # order | manual
    status      = Column(String(8), nullable=False, default="active")    # active | void
    note        = Column(String(255))
    name        = Column(String(120))
    username    = Column(String(64))
    created_at  = Column(DateTime(timezone=True), nullable=False,
                         default=lambda: datetime.now(timezone.utc))


# Отдельная фабрика сессий для данных магазина (не мешает сессиям отзывов).
DocSession = sessionmaker(bind=engine, expire_on_commit=False)

try:
    Base.metadata.create_all(engine)       # создаст все таблицы, если их ещё нет
except Exception:
    log.exception("Не удалось подключиться к базе — проверьте DATABASE_URL")


def _get_or_create_loyalty(db, tg_id, lock=False):
    q = db.query(LoyaltyUser).filter(LoyaltyUser.telegram_id == tg_id)
    if lock:
        q = q.with_for_update()          # блокировка строки в PostgreSQL (в SQLite игнорируется)
    user = q.first()
    if user is None:
        user = LoyaltyUser(telegram_id=tg_id, points_balance=0, total_spent=0)
        db.add(user)
        try:
            db.flush()
        except IntegrityError:           # параллельный запрос успел создать запись
            db.rollback()
            user = q.first()
    return user


def loyalty_get(tg_id):
    """Баланс покупателя; если записи нет — создаёт с нулевым балансом."""
    with DocSession() as db:
        try:
            user = _get_or_create_loyalty(db, tg_id)
            db.commit()
            return {"telegram_id": user.telegram_id, "points_balance": user.points_balance}
        except Exception:
            db.rollback()
            raise


def _log_loyalty(db, tg_id, delta, balance_after, kind, note):
    if delta:
        db.add(LoyaltyLog(telegram_id=tg_id, delta=int(delta), balance_after=int(balance_after),
                          kind=kind, note=(note or "")[:255]))


def loyalty_apply(tg_id, spend, earn, paid, note=""):
    """Списывает spend баллов, начисляет earn баллов, добавляет paid к total_spent — одной транзакцией.
    Бросает ValueError, если на балансе не хватает баллов. Возвращает новый баланс."""
    with DocSession() as db:
        try:
            user = _get_or_create_loyalty(db, tg_id, lock=True)
            if spend > user.points_balance:
                raise ValueError("not enough points")
            after_spend = user.points_balance - spend
            user.points_balance = after_spend + earn
            user.total_spent = float(user.total_spent or 0) + paid
            _log_loyalty(db, tg_id, -spend, after_spend, "order", note)
            _log_loyalty(db, tg_id, earn, user.points_balance, "order", note)
            db.commit()
            return user.points_balance
        except Exception:
            db.rollback()
            raise


def loyalty_revert(tg_id, spend, earn, paid, note=""):
    """Обратная операция при отмене заказа: возвращает списанные баллы, забирает начисленный кешбэк."""
    with DocSession() as db:
        try:
            user = _get_or_create_loyalty(db, tg_id, lock=True)
            old = user.points_balance
            user.points_balance = max(0, old + spend - earn)
            user.total_spent = max(0.0, float(user.total_spent or 0) - paid)
            _log_loyalty(db, tg_id, user.points_balance - old, user.points_balance, "order", note)
            db.commit()
            return user.points_balance
        except Exception:
            db.rollback()
            raise


MAX_ADMIN_POINTS = 1_000_000


def loyalty_admin_adjust(tg_id, action, amount, note):
    """Ручная корректировка баланса из админки. action: add | subtract | set | reset.
    Баланс не уходит ниже нуля. Возвращает (старый_баланс, новый_баланс)."""
    with DocSession() as db:
        try:
            user = _get_or_create_loyalty(db, tg_id, lock=True)
            old = user.points_balance
            if action == "add":
                new = old + amount
            elif action == "subtract":
                new = max(0, old - amount)
            elif action == "set":
                new = amount
            else:  # reset
                new = 0
            user.points_balance = new
            _log_loyalty(db, tg_id, new - old, new, "admin", note)
            db.commit()
            return old, new
        except Exception:
            db.rollback()
            raise


def _load_docs(model):
    with DocSession() as db:
        rows = db.query(model).order_by(model.id).all()
        return [dict(r.data) for r in rows]


def _save_docs(model, items):
    """Синхронизирует таблицу со списком items: новые добавляет, изменённые обновляет,
    пропавшие удаляет. Неизменённые строки не трогаются."""
    new = {int(it["id"]): it for it in items}
    with DocSession() as db:
        try:
            existing = {r.id: r for r in db.query(model).all()}
            for rid, row in existing.items():
                if rid not in new:
                    db.delete(row)
            for rid, it in new.items():
                row = existing.get(rid)
                if row is None:
                    db.add(model(id=rid, data=it))
                elif row.data != it:
                    row.data = it
            db.commit()
        except Exception:
            db.rollback()
            raise


try:
    from PIL import Image, ImageOps
except Exception:          # Pillow не установлен — фото сохраним как есть
    Image = None


def prepare_image(raw, ext):
    """Сжимает фото (до 1600 px, WebP), чтобы база не пухла. Возвращает (bytes, content_type, ext)."""
    fallback_type = EXT_MIME.get(ext, "application/octet-stream")
    if Image is None:
        return raw, fallback_type, ext
    try:
        img = Image.open(io.BytesIO(raw))
        if getattr(img, "n_frames", 1) > 1:          # анимированный gif/webp — не трогаем
            return raw, fallback_type, ext
        img = ImageOps.exif_transpose(img)
        img.thumbnail((1600, 1600))
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "transparency" in img.info or img.mode in ("P", "LA") else "RGB")
        buf = io.BytesIO()
        img.save(buf, "WEBP", quality=85, method=4)
        return buf.getvalue(), "image/webp", ".webp"
    except Exception:
        abort(400, description="Не удалось прочитать изображение")


def purge_unused_images(candidate_urls):
    """Удаляет из базы фото, на которые больше не ссылается ни один товар."""
    names = {u.rsplit("/", 1)[-1] for u in candidate_urls if isinstance(u, str) and u.startswith("/uploads/")}
    if not names:
        return
    still_used = set()
    for p in _load_docs(Product):
        for u in (p.get("images") or []) + [p.get("image")]:
            if isinstance(u, str):
                still_used.add(u.rsplit("/", 1)[-1])
    unused = names - still_used
    if not unused:
        return
    with DocSession() as db:
        try:
            db.query(StoredImage).filter(StoredImage.filename.in_(unused)).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Не удалось удалить неиспользуемые фото")


def seed_from_files_once():
    """Разовый перенос: если в базе ещё пусто, берём products/orders/questions/promos из *.json
    и фото из папки uploads/. Повторно не запускается (флаг в таблице meta)."""
    try:
        with DocSession() as db:
            if db.get(Meta, "seeded_v1"):
                return
        for model, path in ((Product, PRODUCTS_FILE), (Order, ORDERS_FILE),
                            (Question, QUESTIONS_FILE), (Promo, PROMOS_FILE)):
            if os.path.exists(path) and not _load_docs(model):
                with open(path, "r", encoding="utf-8") as f:
                    items = json.load(f)
                if items:
                    _save_docs(model, items)
                    log.info("Перенесено в базу: %s (%d)", model.__tablename__, len(items))
        if os.path.isdir(UPLOAD_DIR):
            with DocSession() as db:
                for fn in os.listdir(UPLOAD_DIR):
                    ext = os.path.splitext(fn)[1].lower()
                    if ext in ALLOWED_IMAGE_EXT and not db.get(StoredImage, fn):
                        with open(os.path.join(UPLOAD_DIR, fn), "rb") as f:
                            db.add(StoredImage(filename=fn, data=f.read(),
                                               content_type=EXT_MIME.get(ext, "application/octet-stream")))
                db.commit()
        with DocSession() as db:
            db.add(Meta(key="seeded_v1", value=datetime.now(timezone.utc).isoformat()))
            db.commit()
    except Exception:
        log.exception("Не удалось выполнить первичный перенос данных в базу")


@app.teardown_appcontext
def _close_db_session(exc=None):
    SessionLocal.remove()


REVIEW_MAX_TEXT = 2000
REVIEW_MAX_NAME = 64
REVIEW_MAX_PENDING = 3      # максимум неодобренных отзывов от одного пользователя


def review_keyboard(review_id):
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("✅ Одобрить", callback_data=f"rv:ok:{review_id}"),
        types.InlineKeyboardButton("❌ Отклонить", callback_data=f"rv:no:{review_id}"),
    )
    return kb


def notify_admins_new_review(review_id, author_name, username, telegram_id, rating, text):
    who = f"{author_name} (@{username})" if username else f"{author_name} (ID {telegram_id})"
    shown = text if len(text) <= 3000 else text[:3000] + "…"
    admin_text = (
        "💬 Новый отзыв на модерацию!\n"
        f"Автор: {who}\n"
        f"Оценка: {'⭐' * rating} ({rating}/5)\n"
        f"Текст: \"{shown}\""
    )
    kb = review_keyboard(review_id)
    for admin_id in ADMIN_CHAT_IDS:
        try:
            bot.send_message(admin_id, admin_text, reply_markup=kb)
        except Exception as e:
            log.warning("Не удалось уведомить администратора %s: %s", admin_id, e)


# --- API отзывов ------------------------------------------------------

@app.route("/api/reviews", methods=["GET"])
def get_reviews():
    db = SessionLocal()
    try:
        items = (
            db.query(Review)
            .filter(Review.is_approved.is_(True))
            .order_by(Review.created_at.desc(), Review.id.desc())
            .all()
        )
        count = len(items)
        average = round(sum(r.rating for r in items) / count, 1) if count else 0
        return jsonify({
            "reviews": [r.to_public() for r in items],
            "average": average,       # напр. 4.8 (из 5)
            "count": count,
        })
    except Exception:
        log.exception("Не удалось загрузить отзывы")
        return jsonify({"error": "Не удалось загрузить отзывы"}), 500


@app.route("/api/reviews", methods=["POST"])
def create_review():
    data = request.get_json(force=True, silent=True) or {}

    try:
        telegram_id = int(data.get("telegram_id"))
        if telegram_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        abort(400, description="Не удалось определить Telegram-аккаунт")

    author_name = " ".join(str(data.get("author_name") or "").split())[:REVIEW_MAX_NAME]
    text = str(data.get("text") or "").strip()
    username = re.sub(r"[^A-Za-z0-9_]", "", str(data.get("username") or "").lstrip("@"))[:64]
    if not author_name:
        abort(400, description="Не указано имя автора")
    if not text:
        abort(400, description="Напишите текст отзыва")
    if len(text) > REVIEW_MAX_TEXT:
        abort(400, description=f"Отзыв слишком длинный (максимум {REVIEW_MAX_TEXT} символов)")

    raw_rating = data.get("rating")
    try:
        if isinstance(raw_rating, bool):
            raise ValueError
        rating = int(raw_rating)
    except (TypeError, ValueError):
        abort(400, description="Поставьте оценку от 1 до 5")
    if not 1 <= rating <= 5:
        abort(400, description="Оценка должна быть от 1 до 5")

    db = SessionLocal()
    try:
        pending = (
            db.query(func.count(Review.id))
            .filter(Review.telegram_id == telegram_id, Review.is_approved.is_(False))
            .scalar()
        )
        if pending >= REVIEW_MAX_PENDING:
            return jsonify({"error": "Ваши прошлые отзывы ещё на модерации — подождите немного"}), 429

        review = Review(
            telegram_id=telegram_id,
            author_name=author_name,
            rating=rating,
            text=text,
            is_approved=False,          # виден только после одобрения админом
        )
        db.add(review)
        db.commit()
        review_id = review.id
    except Exception:
        db.rollback()
        log.exception("Не удалось сохранить отзыв")
        return jsonify({"error": "Не удалось сохранить отзыв"}), 500

    notify_admins_new_review(review_id, author_name, username, telegram_id, rating, text)
    return jsonify({"ok": True, "review_id": review_id, "status": "pending"}), 201


# --- Админ-панель: все отзывы и удаление --------------------------------

@app.route("/api/admin/reviews", methods=["GET"])
def admin_get_reviews():
    require_admin()
    db = SessionLocal()
    try:
        items = db.query(Review).order_by(Review.created_at.desc(), Review.id.desc()).all()
        return jsonify([r.to_admin() for r in items])
    except Exception:
        log.exception("Не удалось загрузить отзывы для админ-панели")
        return jsonify({"error": "Не удалось загрузить отзывы"}), 500


@app.route("/api/admin/reviews/<int:rid>", methods=["DELETE"])
def admin_delete_review(rid):
    require_admin()
    db = SessionLocal()
    try:
        review = db.get(Review, rid)
        if review is None:
            abort(404, description="Отзыв не найден")
        db.delete(review)
        db.commit()
    except Exception as e:
        db.rollback()
        if getattr(e, "code", None) == 404:
            raise
        log.exception("Не удалось удалить отзыв %s", rid)
        return jsonify({"error": "Не удалось удалить отзыв"}), 500
    return "", 204


# --- Модерация кнопками в Telegram -------------------------------------

REVIEW_APPROVED_TEXT = "✅ Отзыв одобрен и опубликован в магазине"
REVIEW_REJECTED_TEXT = "❌ Отзыв отклонен"
REVIEW_DONE_TEXT = "ℹ️ Этот отзыв уже обработан"


def _finish_moderation_message(call, new_text):
    """Заменяем текст сообщения админа (кнопки при этом исчезают)."""
    try:
        bot.edit_message_text(new_text, call.message.chat.id, call.message.message_id)
    except Exception as e:
        log.warning("Не удалось обновить сообщение модерации: %s", e)


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("rv:"))
def on_review_moderation(call: types.CallbackQuery):
    # кнопки доступны только администраторам
    if not call.from_user or call.from_user.id not in ADMIN_CHAT_IDS:
        bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
        return

    try:
        _, action, raw_id = call.data.split(":")
        review_id = int(raw_id)
        if action not in ("ok", "no"):
            raise ValueError
    except ValueError:
        bot.answer_callback_query(call.id, "Некорректные данные кнопки", show_alert=True)
        return

    db = SessionLocal()
    try:
        review = db.get(Review, review_id)

        # удалён или уже одобрен другим админом
        if review is None or review.is_approved:
            bot.answer_callback_query(call.id, "Этот отзыв уже обработан")
            _finish_moderation_message(call, REVIEW_DONE_TEXT)
            return

        if action == "ok":
            review.is_approved = True
            db.commit()
            result_text = REVIEW_APPROVED_TEXT
        else:
            db.delete(review)
            db.commit()
            result_text = REVIEW_REJECTED_TEXT
    except Exception:
        db.rollback()
        log.exception("Ошибка модерации отзыва %s", review_id)
        bot.answer_callback_query(call.id, "Ошибка базы данных, попробуйте ещё раз", show_alert=True)
        return
    finally:
        SessionLocal.remove()

    bot.answer_callback_query(call.id, "Готово")
    _finish_moderation_message(call, result_text)


# --- Вспомогательные функции для товаров и авторизации админа -----------

# Данные лежат в json-файлах, а gunicorn работает в нескольких потоках —
# блокировка не даёт двум запросам одновременно списать/перезаписать остатки.
DATA_LOCK = threading.RLock()


def locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with DATA_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def require_admin():
    if not ADMIN_PASSWORD:
        abort(403, description="ADMIN_PASSWORD не задан на сервере")
    supplied = request.headers.get("X-Admin-Password", "")
    if supplied != ADMIN_PASSWORD:
        abort(401, description="Неверный пароль")


def load_products():
    return _load_docs(Product)


def save_products(items):
    _save_docs(Product, items)


def load_orders():
    return _load_docs(Order)


def save_orders(items):
    _save_docs(Order, items)


def load_questions():
    return _load_docs(Question)


def save_questions(items):
    _save_docs(Question, items)


def load_promos():
    return _load_docs(Promo)


def save_promos(items):
    _save_docs(Promo, items)


seed_from_files_once()


def replace_catalog_once(flag="catalog_ss1"):
    """Разовая замена каталога: все прежние товары удаляются, вместо них — товары из products.json.
    Заказы, баллы и промокоды не затрагиваются. Выполняется один раз (флаг в таблице meta)."""
    try:
        with DocSession() as db:
            if db.get(Meta, flag):
                return
        with open(PRODUCTS_FILE, "r", encoding="utf-8") as f:
            items = json.load(f)
        if not items:
            return
        old_urls = [u for p in _load_docs(Product) for u in (p.get("images") or []) + [p.get("image")]]
        _save_docs(Product, items)                      # лишние (старые) удаляются, новые добавляются
        purge_unused_images(old_urls)                   # фото старых товаров тоже чистим
        with DocSession() as db:
            db.add(Meta(key=flag, value=datetime.now(timezone.utc).isoformat()))
            db.commit()
        log.info("Каталог заменён: %d товаров", len(items))
    except Exception:
        log.exception("Не удалось заменить каталог")


replace_catalog_once()


def fmt_price(n):
    n = float(n)
    if n.is_integer():
        return f"{int(n):,}".replace(",", " ") + " ₽"
    return f"{n:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def sanitize_images(raw):
    if isinstance(raw, list):
        return [str(u).strip() for u in raw if isinstance(u, (str,)) and str(u).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def sanitize_badge(raw):
    b = str(raw or "").strip().lower()
    return b if b in ALLOWED_BADGES else None


def sanitize_stock(raw):
    """Остаток на складе: целое >= 0 либо None (None = учёт не ведётся, товар без ограничений)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return None
    return max(0, min(v, 1_000_000))


def qty_by_product(items):
    """Суммарное количество по id товара (один товар может быть в корзине с разными вкусами)."""
    totals = {}
    for i in items:
        try:
            pid = int(i.get("id"))
            qty = int(i.get("qty") or 1)
        except (TypeError, ValueError, AttributeError):
            continue
        totals[pid] = totals.get(pid, 0) + qty
    return totals


def check_stock(items, products_list=None, by_id=None):
    """Только проверяет, хватает ли остатков (ничего не списывает). Возвращает текст ошибки либо None."""
    totals = qty_by_product(items)
    if by_id is None:
        by_id = {p.get("id"): p for p in (products_list or load_products())}
    for pid, qty in totals.items():
        p = by_id.get(pid)
        if not p or p.get("stock") is None:
            continue
        have = int(p["stock"])
        if have <= 0:
            return f"«{p.get('name')}» — нет в наличии"
        if qty > have:
            return f"«{p.get('name')}» — доступно только {have} шт."
    return None


def reserve_stock(items):
    """Проверяет остатки и списывает их. Возвращает текст ошибки либо None. Вызывать под DATA_LOCK."""
    totals = qty_by_product(items)
    products_list = load_products()
    by_id = {p.get("id"): p for p in products_list}
    err = check_stock(items, by_id=by_id)
    if err:
        return err
    changed = False
    for pid, qty in totals.items():
        p = by_id.get(pid)
        if p and p.get("stock") is not None:
            p["stock"] = max(0, int(p["stock"]) - qty)
            changed = True
    if changed:
        save_products(products_list)
    return None


def shift_stock(items, sign):
    """Возвращает (sign=+1) или снова списывает (sign=-1, не ниже нуля) остатки по позициям заказа."""
    totals = qty_by_product(items)
    products_list = load_products()
    changed = False
    for p in products_list:
        qty = totals.get(p.get("id"))
        if qty and p.get("stock") is not None:
            p["stock"] = max(0, int(p["stock"]) + sign * qty)
            changed = True
    if changed:
        save_products(products_list)


def sanitize_old_price(raw):
    if raw in (None, ""):
        return None
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


# --- Промокоды -----------------------------------------------------------

def sanitize_positive_int(raw):
    """Возвращает положительное целое либо None, если значение не задано/некорректно."""
    if raw in (None, ""):
        return None
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def find_promo_by_code(code):
    code_norm = (code or "").strip().upper()
    if not code_norm:
        return None
    promos = load_promos()
    return next((p for p in promos if p.get("code") == code_norm), None)


def validate_promo_for_use(promo, subtotal, customer_chat_id=None):
    """Проверяет, что промокод можно применить к заказу на сумму subtotal.
    Возвращает текст ошибки либо None, если всё в порядке."""
    if not promo:
        return "Промокод не найден"
    if not promo.get("active", True):
        return "Промокод больше не активен"
    max_uses = promo.get("max_uses")
    if max_uses is not None and int(promo.get("used_count") or 0) >= int(max_uses):
        return "Лимит использований промокода исчерпан"
    min_total = promo.get("min_total")
    if min_total is not None and subtotal < int(min_total):
        return f"Промокод действует от суммы заказа {fmt_price(min_total)}"
    if customer_chat_id and has_customer_used_promo(promo.get("code"), customer_chat_id):
        return "Вы уже использовали этот промокод"
    return None


def has_customer_used_promo(promo_code, customer_chat_id):
    """Проверяет, применял ли этот покупатель данный промокод ранее
    (отменённые заказы не считаются использованием)."""
    if not promo_code or not customer_chat_id:
        return False
    orders = load_orders()
    return any(
        o.get("promo_code") == promo_code
        and o.get("customer_chat_id") == customer_chat_id
        and o.get("status") not in CANCEL_STATUSES
        for o in orders
    )


def compute_promo_discount(promo, subtotal):
    if promo.get("type") == "percent":
        discount = subtotal * float(promo.get("value") or 0) / 100.0
    else:
        discount = float(promo.get("value") or 0)
    discount = max(0.0, min(discount, subtotal))
    return int(round(discount))


# --- Статусы заказа и их связь со складом/баллами ------------------------
# new / contacted  — «в обработке»: остатки НЕ списаны, кешбэк не начислен (баллы к оплате зарезервированы)
# accepted / done  — «принят»: остатки списаны, кешбэк начислен
# rejected / cancelled — «отклонён» / «отменён»: остатки не списаны, баллы возвращены
PENDING_STATUSES = {"new", "contacted"}
ACCEPTED_STATUSES = {"accepted", "done"}
CANCEL_STATUSES = {"rejected", "cancelled"}
ALL_STATUSES = PENDING_STATUSES | ACCEPTED_STATUSES | CANCEL_STATUSES


def _cb_credited(o):
    """Начислен ли кешбэк. У старых заказов флага нет: там кешбэк начислялся сразу вместе со списанием баллов."""
    return bool(o.get("cashback_credited", o.get("loyalty_applied")))


def apply_order_status(o, target):
    """Переводит заказ в статус target и приводит склад и баллы в соответствие.
    Возвращает текст ошибки (заказ при этом не меняется) либо None. Вызывать под DATA_LOCK;
    после успеха вызывающий сохраняет список заказов."""
    tg = o.get("customer_chat_id")
    items = o.get("items") or []
    spend = int(o.get("points_spent") or 0)
    cb = int(o.get("cashback") or 0)
    total = o.get("total") or 0

    have_cb = _cb_credited(o)
    o["cashback_credited"] = have_cb                       # зафиксировать для старых заказов
    have_spend = bool(o.get("loyalty_applied"))
    have_stock = bool(o.get("stock_deducted"))

    want_spend = target not in CANCEL_STATUSES
    want_hold = target in ACCEPTED_STATUSES

    # 1) сначала то, что может не получиться
    spend_acquired = False
    if want_spend and not have_spend and tg:
        try:
            loyalty_apply(tg, spend, 0, 0, f"Оплата баллами, заказ SS-{o.get('id')}")
        except ValueError:
            return "У клиента не хватает баллов, чтобы возобновить заказ"
        spend_acquired = True
        o["loyalty_applied"] = True
    if want_hold and not have_stock:
        err = reserve_stock(items)
        if err:
            if spend_acquired:
                loyalty_revert(tg, spend, 0, 0, f"Возврат баллов, заказ SS-{o.get('id')}")
                o["loyalty_applied"] = False
            return err
        o["stock_deducted"] = True

    # 2) затем освобождение
    if not want_hold and have_stock:
        shift_stock(items, +1)
        o["stock_deducted"] = False
    if tg:
        if want_hold and not have_cb:
            loyalty_apply(tg, 0, cb, total, f"Кешбэк за заказ SS-{o.get('id')}")
            o["cashback_credited"] = True
        elif not want_hold and have_cb:
            loyalty_revert(tg, 0, cb, total, f"Отмена кешбэка, заказ SS-{o.get('id')}")
            o["cashback_credited"] = False
        if not want_spend and o.get("loyalty_applied"):
            loyalty_revert(tg, spend, 0, 0, f"Возврат баллов, заказ SS-{o.get('id')}")
            o["loyalty_applied"] = False
    o["status"] = target
    try:
        raffle_sync_order(o)            # билеты розыгрыша: выдать при «принят», аннулировать при отмене
    except Exception:
        log.exception("Не удалось обновить билеты розыгрыша по заказу %s", o.get("id"))
    return None


ORDER_STATUS_TEXT = {
    "new": "в обработке", "contacted": "в обработке", "accepted": "принят", "done": "выполнен",
    "rejected": "отклонён", "cancelled": "отменён",
}


def order_keyboard(order_id):
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("✅ Принять", callback_data=f"ord:ok:{order_id}"),
        types.InlineKeyboardButton("❌ Отклонить", callback_data=f"ord:no:{order_id}"),
    )
    return kb


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("ord:"))
def on_order_moderation(call: types.CallbackQuery):
    if not call.from_user or call.from_user.id not in ADMIN_CHAT_IDS:
        bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
        return
    try:
        _, action, raw_id = call.data.split(":")
        oid = int(raw_id)
        if action not in ("ok", "no"):
            raise ValueError
    except ValueError:
        bot.answer_callback_query(call.id, "Некорректные данные кнопки", show_alert=True)
        return

    def finish(note):
        try:
            base = call.message.text or ""
            bot.edit_message_text(f"{base}\n\n{note}", call.message.chat.id, call.message.message_id)
        except Exception as e:
            log.warning("Не удалось обновить сообщение заказа: %s", e)

    with DATA_LOCK:
        orders = load_orders()
        order = next((o for o in orders if o.get("id") == oid), None)
        if order is None:
            bot.answer_callback_query(call.id, "Заказ не найден", show_alert=True)
            finish("ℹ️ Заказ не найден")
            return
        if order.get("status") not in PENDING_STATUSES:
            bot.answer_callback_query(call.id, "Этот заказ уже обработан")
            finish(f"ℹ️ Уже обработан: {ORDER_STATUS_TEXT.get(order.get('status'), order.get('status'))}")
            return
        try:
            err = apply_order_status(order, "accepted" if action == "ok" else "rejected")
            if not err:
                save_orders(orders)
        except Exception:
            log.exception("Ошибка обработки заказа %s", oid)
            bot.answer_callback_query(call.id, "Ошибка базы данных, попробуйте ещё раз", show_alert=True)
            return
        if err:
            bot.answer_callback_query(call.id, err, show_alert=True)   # напр. не хватает остатка — кнопки остаются
            return
        accepted = action == "ok"

    bot.answer_callback_query(call.id, "Готово")
    finish("✅ Заказ принят" if accepted else "❌ Заказ отклонён")
    chat_id = order.get("customer_chat_id")
    if chat_id:
        try:
            if accepted:
                cb = int(order.get("cashback") or 0)
                bot.send_message(chat_id, f"✅ Ваш заказ SS-{oid} принят!\n\nМы свяжемся с вами в этом чате."
                                 + (f"\nНачислен кешбэк: {cb} б." if cb else ""))
            else:
                sp = int(order.get("points_spent") or 0)
                bot.send_message(chat_id, f"❌ К сожалению, заказ SS-{oid} отклонён."
                                 + (f"\nСписанные баллы ({sp} б.) возвращены." if sp else "")
                                 + f"\nЕсли остались вопросы — напишите менеджеру {CONTACT_TEXT}.")
        except Exception as e:
            log.warning("Не удалось уведомить покупателя о статусе заказа: %s", e)



BRAND_DIR = os.path.join(APP_DIR, "brand")
_BRAND_CACHE = {}


# Картинки бота встроены прямо в код (аватарка и картинка для /start) — работают, даже если папки brand/ нет.
_EMBEDDED_BRAND_B64 = {
    "avatar.jpg": (
    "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"
    "AFz1FjnkkMYjc/7EbRaGoZ6Pn2GPid8bHvI9NOV8+7yh3jm8k1tHavsebcsSJ7tfOE/9tRP8E7tJT/SzLHyqj9mRyq8dIgvO7bvJ"
    "QbS+P/SnLHyqj9mU/goNpf8AGnLHyqj9mOU46Tgd2P4KPaV/GjK/yqj9kH8FNtL/AI0Za/paj9mOVbldKrytx3Td5KTab6GZ8rr/"
    "AOLUfshMvkqdq7WrZjuV5H9n21Omv/lE+mnK6YgdjM+eT+22ZBpJKmTK8WO0sfOdLgVUlUv9Gmkn9Q68VdJPQ1MlPUxup6iFyskh"
    "kYqPjVOlFReKKU4oVeXKAQIVSSgAeYbJ9o2I7J9o2X834XI5K/Catk7Uu4SMTg9i+D2Xop97sn5xwzaDlTB8yYPLv8LxWkiraWX3"
    "bJE1T4U6FPzwOc4+svkudp37qthdfleon3lblmuWGNjuymmTeR/E/eoa677tMXc5VEuLPFqp1RrFJBDxiqLeaxpCninjJBDnHXhG"
    "8iHDaKm87q0YvtacV9SCLtDlWR/Y/DlVeEs/H8Rptbycn3afDjMTq99UvVOjoQ8NxN32YxuOiY/7XptJ6j36+gz9JzWPYkzCqCar"
    "kS+1vBnevYietTiMBoX4dQaz8+snXfTv98vZ+g9TTj6Meu3VPTPU2Se+M0zjVI4xTG+LSEO54l414tUN+t3F5iauD1NPjsaX+bN3"
    "dWxnpwKvFfWxePqvPJ4ZmTRxyRqx8bk1a5nVeimWX02Pb4Kx/wCk4XKuuA10mBSP+10as+Hvf967Y/5i/NYfFT/u4f5j5ufxY/5j"
    "ypvXHMFtLNObjNojHNEMNDBxHDWGhhnY7vHMb3Dhw1g+MS3uUc0skyNujRsfd3C0W12g9rQoZH1dBsfpoKb0+sc3RrmeIXOhTTVP"
    "H6RoqL2z1jvS9YEJp0E7u3o6C6RXO17xjWdhPQi0FQfubi6QlujI6MU5pu3ZVadeknqesG6Ujdm1Yhbox06yWr0BY7xNFgWFvUsy"
    "2E7s02BYPUdZbAsNVgbknqes264E2O8TVuwSIdQy7nXpPBts2xHLO2vK8mF45RM85ZGvmuJRs0npndiovamvSxeCnsSwHR3E47Lh"
    "ZZUzK4XsfEjaXkPF9l2esXyxjce7raCXS9nRKxeLJE8HpYqHi6qd3fKd5Lgw3MWSsyRRsSeupqiind2ru1Y+P5nPOjMkx9l4+79X"
    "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"
    "sASqFbDVult480ngnR8oBSU9vF3MT5yd7bwjZu0+cv6WqhaWizPbeFo63Qi00i0Kt4haNtIVLSySXNKvGOFvLReUtwt414txaVYp"
    "/WFvGOKl+rdJcJcPc0U5pbp0l4p415XdrI5GJ0rwQdOkXFFU0V9HLh86wzpo9Pcc/pMrndhPU9LeZXG6rgfSPYyTg9W6mOZug6dI"
    "f1hbxkvB3qFK5Gk9OqNifNKyNjL5HrojD3VlfBWYDg8VMntnTIve9ek8F2c4EtdiT8QlZ7FTe1+Lv7D2icO/Z3+GObbn32B612w5"
    "LXMeDJX00d1dSNVURv3Rvan6UPZotzd41WL2mejdlo2TPH7I1bbqzmcdNo19yaoXHlG1DJq5TzE98LNMPq1V8VnYvaz6jxWN3PP0"
    "zTtx8jVNmP3fZ69k24TKfdyMLjkIXHGU5yEK8CucRlHIQuN8Mhxcam2Fxx54ubKOUhcb4XHGQuNkLjgzjkyjkGGqN1vQZI1HtccO"
    "UcmUbY3eiaY1MUZpYcecY2NbXDY3GZFNEamFjOxpYORyGdrhiKZWM7Di/WKMLsKVRfnBa1wFrCBWwLBltha0ojpOneFg7dhux06T"
    "YFg5UIsHTpVgWDbAsHTpdobsbaWai9o6dL3ZNgy0mwjqqrWk2l7SWtHRSwsiFrSzWlUdAWAWCARaSBUVKOaXKqgClQoqDxdpYIc0"
    "ra0c4qqAIItGWBulAS5pHgaLUb78oru5NAFbq3p5gO7mDLAsAVYTuy9pICrAGKguwuso8CbSHgQ7mFXc5Czhby65bhbxrucUeWCn"
    "injXdcW4t1PS3lOqXeKeSt1VVFOJc4qq3E9T0l5Us8qR1HS5lWVyq9Xvf78zqhp9ARIOnWeRyuTiuoqQY5wpziep6S5pWlo5cSrI"
    "qaBL5JV0Qs89h7PMueawric6eySppF4M7/hKbM+Tqly48mwbCosFw2Kki6jU4u717VN4AcLmAAXA8azvlWHNuAzUUnNk68cnaxyd"
    "CnWesoJ8Jr5aSoj3U8KqxUO3R6k2z5E8+iXG6KO+eFNKhjfTZ3+tPoPovpHnfobP0tl9q9jwPJ9F/Tz+K9SU5tjUwQ9Q2U59nsfS"
    "Vvhcb6c42FxuhcceUc2cclC43QnHwdptjccOccmcbY3GuLvMEamuNThzjmyjbGprjdzTBG41Rqcucc9jY1w6N2hljUcw5LGNjU12"
    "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"
    ),
    "hero_bot.jpg": (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAMCAgMCAgMDAwMEAwMEBQgFBQQEBQoHBwYIDAoMDAsKCwsNDhIQDQ4RDgsLEBYQERMU"
    "FRUVDA8XGBYUGBIUFRT/2wBDAQMEBAUEBQkFBQkUDQsNFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQU"
    "FBQUFBQUFBT/wAARCALQBQADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUF"
    "BAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVW"
    "V1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi"
    "4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC"
    "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVm"
    "Z2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq"
    "8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDyeiiiv6gPswooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKA"
    "CkalpGoAbRRRSuAUUUUrgI3SkpW6UlIAprU6mk1IhKQnFLSNUkjT0ptOJ4ph6UgGucUylJzSVICE0w9acetMPWoYBSHpS00nNQyW"
    "NamM3FOJ5qJjk1myWJTGpzUxqliE6VGxyaeTUZ61kxDWqM96kbrUbd6ybJGNUbd6cxA+tMJ61mwI2prU5jTGOKyZBG1RnrTiepph"
    "NZMkY1Rsaeaic81kxMaxqNq1Y9Bn8nz7lksoM43TnDHrnC9SeOnGabJe6bYqBb2xvJwTmW5+52HCjqDz15Fc7l2IuUbTTLrUM/Z4"
    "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"
    "SoqlXpVGiHL1p69KYvWnDrTLRKOtSLUQ6VItM0RKh4qVDUK8ipU7VaNUSqcGpV5qJakQ4yKpGqJ061KvWoVPNSrzVI1RItSr1qJa"
    "lXrVGqJF7VLUS9qlqkaolHSpV6VEOlSr0q0bLYlWpF7VGtSDtTNESp2qVOtQp1qZOtaGyJF609aYvWnrTNIki9qkXrUa9qkXrVmq"
    "HDrUi1GOtSLQWh46U8dKYOlPHSqLFHWnjrTB1p461SLQ6iiimNDh0p46UwdKeOlNFBTh0ptOHSkULSr1pKVetAxaUdaSlHWqKHUU"
    "UUEoKKKKZQUUUUAFFFFAHYUUUV+vXPkLhRRRRcdwoooouFwoooouGgUUUUXDQKKKKdw0Ciiii4aBRRRRcLBRRRRcLBRRRRcLBRRR"
    "RcLBRRRRcLBRRQTipAKKTdSb6BCk4ptNLE0UriFJppOKGOBUZJNIB27Hemk5pKQnFJgLnFITmkpCcVDYAelNpSc00mpbJAmmE4pS"
    "cUwmpuSBNMJpajY5NQ2AhOTSE0jGkPSobEITimFqGaoyc1mxAzVGxpzGmGs2xCE8VchsVt4Vur1SsBGY4gcNMfT2HqfTp1qY2Uel"
    "Qxz3YD3DDMdqR+Rf29u/51m3l5NfTeZPIZHxjJ7D6Vg3zbbEXHahqDX0oO1YolyI4UGFQf56mqTGlY0wmp22EI3SmHrSs1RlqybJ"
    "BjUTGlY0wmsmIa5qMnNOJzTDWTYrjXNRk8U5jk1GxrJskY1RsaeTUZ61kyRrUw8081GelZMGMaoz1p7daYe9ZskjbljTW71PBbS3"
    "UyxQRPNK3RI1LMeM8AVtQ+DriNVl1S4h0i3Zd4M7AyOMZ+VAckjjIODz+FZPUW5zR60sFtNdzLFBE80rfdSNSzHjPAFdH9o8M6fG"
    "yrZ3erTZCl5pPJTjOWXbzzxwf/11rrxnqLwtDa+TpkDctHYRiIFs/ez1zwBwegrN2FsRweCdVkiWeeJLC2P3p7yQRqnOPmB+YZPA"
    "47il/sbRdP5vtZ+0yJ9+30+Ivuz02yH5e4J49R1rFubma8maaeV5pWxmSRizHsMk1DtrNtE6G8dX0CyG210R7tk5jnvbg5J6jci/"
    "KQDxjuB70w+OLyAbrKz0/TJTwZbS2CsV/unOeOh/AVgtUZ5qHJhdmreeL9avJA8mpXCkDbiJ/LGPouB+NZFzcTXkzTTyvPK33pJG"
    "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"
    ),
}


def _brand_bytes(name):
    """Файл из brand/ (кэшируется в памяти). None, если файла нет."""
    if name not in _BRAND_CACHE:
        try:
            with open(os.path.join(BRAND_DIR, name), "rb") as f:
                _BRAND_CACHE[name] = f.read()
        except OSError:
            import base64 as _b64
            emb = _EMBEDDED_BRAND_B64.get(name)
            _BRAND_CACHE[name] = _b64.b64decode(emb) if emb else None
    return _BRAND_CACHE[name]


def setup_bot_profile():
    """Один раз: описание бота и аватарка из brand/avatar.jpg (аватарку ставим, если Bot API это позволяет)."""
    try:
        with DocSession() as db:
            if db.get(Meta, "bot_profile_ss1"):
                return
        try:
            bot.set_my_description("STREET SHOP — вейп шоп. На рынке с 2021 года. Доступные цены, акции и быстрая бесплатная доставка. 18+")
            bot.set_my_short_description("STREET SHOP — вейп шоп · 18+")
        except Exception:
            log.warning("Не удалось задать описание бота", exc_info=True)
        avatar = _brand_bytes("avatar.jpg")
        if avatar:
            try:
                from telebot import apihelper
                import json as _json
                apihelper._make_request(
                    BOT_TOKEN, "setMyProfilePhoto", method="post",
                    params={"photo": _json.dumps({"type": "static", "photo": "attach://avatar"})},
                    files={"avatar": ("avatar.jpg", avatar, "image/jpeg")})
            except Exception:
                log.warning("Аватарку бота не удалось поставить автоматически — задайте её в @BotFather (/setuserpic, файл brand/avatar.jpg)", exc_info=True)
        with DocSession() as db:
            db.add(Meta(key="bot_profile_ss1", value=datetime.now(timezone.utc).isoformat()))
            db.commit()
    except Exception:
        log.exception("Ошибка настройки профиля бота")


# --- Telegram handlers -------------------------------------------------

@bot.message_handler(commands=["start"])
def cmd_start(message: types.Message):
    if not BASE_URL:
        bot.send_message(
            message.chat.id,
            "STREET SHOP: мини-апп ещё не сконфигурирован (не задан WEBHOOK_URL)."
        )
        return

    keyboard = types.InlineKeyboardMarkup()
    keyboard.add(
        types.InlineKeyboardButton(
            text="🎄 Открыть STREET SHOP",
            web_app=types.WebAppInfo(url=BASE_URL + "/")
        )
    )

    try:
        _rf = raffle_featured(load_raffles())
    except Exception:
        _rf = None
    if _rf and _rf.get("status") == "active":
        keyboard.add(
            types.InlineKeyboardButton(
                text="🎁 Розыгрыш — выиграй приз!",
                web_app=types.WebAppInfo(url=BASE_URL + "/")
            )
        )

    if SHOP_CONTACT:
        keyboard.add(
            types.InlineKeyboardButton(
                text="💬 Связаться с менеджером",
                url=f"https://t.me/{SHOP_CONTACT}"
            )
        )

    is_admin = bool(message.from_user) and message.from_user.id in ADMIN_CHAT_IDS
    if is_admin:
        keyboard.add(
            types.InlineKeyboardButton(
                text="Панель администратора",
                web_app=types.WebAppInfo(url=BASE_URL + "/admin")
            )
        )

    caption = (
        "👋 Всем привет, друзья! Рады видеть вас в нашем магазине!\n\n"
        "Добро пожаловать на официальный BOT-канал нашего магазина STREETSHOP ! 💨\n\n"
        "Здесь вы всегда сможете найти:\n"
        "🔥 Актуальные новинки и поступления;\n"
        "💧 Ассортимент и подробную информацию о товарах;\n"
        "🎁 Акции, специальные предложения и розыгрыши;\n\n"
        "Мы постоянно работаем над тем, чтобы делать ваш опыт покупок максимально удобным и приятным.\n\n"
        "Спасибо, что выбираете нас и остаетесь с нами! ❤️\n\n"
        "Устраивайтесь поудобнее — впереди много интересного! 🚀"
    )
    photo = _brand_bytes("hero_bot.jpg")
    if photo:
        try:
            bot.send_photo(message.chat.id, photo, caption=caption, reply_markup=keyboard, parse_mode="Markdown")
            return
        except Exception as e:
            log.warning("Не удалось отправить фото в /start: %s", e)
    bot.send_message(message.chat.id, caption, reply_markup=keyboard, parse_mode="Markdown")


# --- Flask routes --------------------------------------------------------

@app.route("/", methods=["GET"])
def index():
    return send_from_directory(APP_DIR, "index.html")


@app.route("/api/config", methods=["GET"])
def public_config():
    return jsonify({"contact": SHOP_CONTACT, "delivery_fee": DELIVERY_FEE,
                    "free_delivery_from": 0, "delivery_zones": DELIVERY_ZONES,
                    "cashback_percent": CASHBACK_PERCENT, "max_points_percent": MAX_POINTS_PERCENT,
                    "point_value": POINT_VALUE})


@app.route("/api/loyalty/balance", methods=["GET"])
def loyalty_balance():
    """Баланс баллов покупателя. Нет записи — создаём с балансом 0."""
    try:
        tg_id = int(request.args.get("telegram_id", ""))
        if tg_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        abort(400, description="Некорректный telegram_id")
    try:
        return jsonify(loyalty_get(tg_id))
    except Exception:
        log.exception("Не удалось получить баланс баллов")
        return jsonify({"error": "Не удалось получить баланс"}), 500


def parse_points(raw):
    """points_to_spend → целое число >= 0 (баллы списываются только целыми)."""
    if raw in (None, ""):
        return 0
    if isinstance(raw, bool):
        abort(400, description="Некорректное количество баллов")
    try:
        v = float(raw)
        if v < 0 or v != int(v):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        abort(400, description="Укажите количество баллов целым числом")
    return int(v)


def max_points_for(goods_total):
    """Максимум баллов к списанию: скидка в рублях (points * POINT_VALUE) не больше MAX_POINTS_PERCENT от суммы заказа."""
    return max(0, int(goods_total * MAX_POINTS_PERCENT / 100 / POINT_VALUE + 1e-9))


def cashback_points(paid_rub):
    """Кешбэк в баллах: round((сумма_рублями * 3%) / 0,5), округление «half up»."""
    return int(math.floor(paid_rub * CASHBACK_PERCENT / 100 / POINT_VALUE + 0.5 + 1e-9))


def order_loyalty_args(o):
    return (o.get("customer_chat_id"), int(o.get("points_spent") or 0),
            int(o.get("cashback") or 0), o.get("total") or 0)


@app.route("/products.json", methods=["GET"])
def products():
    # каталог берётся из базы; короткий кэш, чтобы не дёргать Neon на каждое открытие
    resp = jsonify(load_products())
    resp.headers["Cache-Control"] = "public, max-age=30"
    return resp


def parse_delivery(raw):
    """Проверяет блок доставки из заказа и возвращает (delivery, error). Только доставка по зонам."""
    raw = raw if isinstance(raw, dict) else {}
    zone_name = (raw.get("zone") or "").strip()
    zone = next((z for z in DELIVERY_ZONES if z["name"] == zone_name), None)
    if not zone:
        return None, "Выберите район доставки"

    address = (raw.get("address") or "").strip()
    if len(address) < 5:
        return None, "Укажите адрес доставки"
    d = {"mode": "delivery", "zone": zone["name"], "point": None, "address": address[:300],
         "asap": True, "date": None, "time": None, "fee": zone["fee"]}

    if not raw.get("asap", True):
        date_s = (raw.get("date") or "").strip()
        time_s = (raw.get("time") or "").strip()
        try:
            datetime.strptime(date_s, "%Y-%m-%d")
            datetime.strptime(time_s, "%H:%M")
        except ValueError:
            return None, "Укажите дату и время"
        d["asap"] = False
        d["date"] = date_s
        d["time"] = time_s
    return d, None


def delivery_text(d):
    if not isinstance(d, dict) or not d:
        return ""
    if d.get("mode") == "delivery":
        fee_txt = fmt_price(d["fee"]) if d.get("fee") else "бесплатно"
        zone = f"{d['zone']}, " if d.get("zone") else ""
        line = f"🚚 Доставка ({fee_txt}): {zone}{d.get('address') or '—'}"
    else:
        line = f"📍 Самовывоз: {d.get('point') or '—'}"
    if d.get("asap", True):
        when = "⚡ Как можно скорее"
    else:
        try:
            day = datetime.strptime(d.get("date", ""), "%Y-%m-%d").strftime("%d.%m")
        except ValueError:
            day = d.get("date") or ""
        when = f"🕒 {day} в {d.get('time') or ''}"
    return line + "\n" + when


@app.route("/api/order", methods=["POST"])
@app.route("/api/orders", methods=["POST"])
@locked
def create_order():
    data = request.get_json(force=True, silent=True) or {}

    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    comment = (data.get("comment") or "").strip()
    items = data.get("items") or []

    if not name or not phone:
        abort(400, description="Укажите имя и телефон")
    if not isinstance(items, list) or not items:
        abort(400, description="Корзина пуста")
    for it in items:
        try:
            if not isinstance(it, dict) or int(it.get("qty") or 1) < 1:
                raise ValueError
        except (TypeError, ValueError):
            abort(400, description="Некорректное количество товара")

    delivery, delivery_err = parse_delivery(data.get("delivery"))
    if delivery_err:
        abort(400, description=delivery_err)

    subtotal = sum(int(i.get("price") or 0) * int(i.get("qty") or 1) for i in items)

    tg_user = data.get("tg_user") or {}
    try:
        customer_chat_id = int(tg_user.get("id")) if tg_user.get("id") else None
    except (TypeError, ValueError):
        customer_chat_id = None
    customer_username = (tg_user.get("username") or "").strip() or None

    promo_code_raw = (data.get("promo_code") or "").strip()
    promo = None
    discount = 0
    if promo_code_raw:
        promo = find_promo_by_code(promo_code_raw)
        promo_err = validate_promo_for_use(promo, subtotal, customer_chat_id)
        if promo_err:
            abort(400, description=promo_err)
        discount = compute_promo_discount(promo, subtotal)

    # --- баллы: проверяем до любых списаний ---
    goods_total = subtotal - discount                       # сумма корзины с учётом промокода
    points_to_spend = parse_points(data.get("points_to_spend"))
    if points_to_spend:
        if not customer_chat_id:
            abort(400, description="Оплата баллами доступна только при заказе из Telegram")
        try:
            balance = loyalty_get(customer_chat_id)["points_balance"]
        except Exception:
            log.exception("Не удалось прочитать баланс баллов")
            return jsonify({"error": "Не удалось проверить баланс баллов"}), 500
        if points_to_spend > balance:
            abort(400, description=f"Недостаточно баллов: на балансе {balance}")
        max_points = max_points_for(goods_total)
        if points_to_spend > max_points:
            abort(400, description=f"Баллами можно оплатить не больше {MAX_POINTS_PERCENT:g}% суммы заказа "
                                   f"(до {max_points} баллов)")

    points_discount = round(points_to_spend * POINT_VALUE, 2)      # скидка в рублях = баллы * 0,5
    total = round(goods_total - points_discount + delivery["fee"], 2)   # к оплате рублями
    cashback = cashback_points(total) if customer_chat_id else 0       # баллы за оплаченные рубли

    # остатки только проверяем: списание — после того, как админ нажмёт «Принять»
    stock_err = check_stock(items)
    if stock_err:
        abort(400, description=stock_err)

    new_balance = None
    if customer_chat_id:
        try:
            # баллы к оплате резервируем сразу, кешбэк начислится при принятии заказа
            new_balance = loyalty_apply(customer_chat_id, points_to_spend, 0, 0, "Оплата баллами нового заказа")
        except ValueError:
            abort(400, description="Недостаточно баллов на балансе")
        except Exception:
            log.exception("Не удалось обновить баланс баллов")
            return jsonify({"error": "Не удалось списать баллы, попробуйте ещё раз"}), 500

    orders = load_orders()
    new_id = (max([o.get("id", 0) for o in orders], default=0) + 1)
    order = {
        "id": new_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "name": name,
        "phone": phone,
        "comment": comment,
        "items": items,
        "subtotal": subtotal,
        "discount": discount,
        "promo_code": promo.get("code") if promo else None,
        "delivery": delivery,
        "total": total,
        "customer_chat_id": customer_chat_id,
        "customer_username": customer_username,
        "status": "new",
        "stock_deducted": False,
        "cashback_credited": False,
        "goods_total": goods_total,
        "points_spent": points_to_spend,
        "points_discount": points_discount,
        "cashback": cashback,
        "loyalty_applied": bool(customer_chat_id),
        "messages": [],
    }
    orders.append(order)
    save_orders(orders)

    if promo:
        promos = load_promos()
        for p in promos:
            if p.get("id") == promo.get("id"):
                p["used_count"] = int(p.get("used_count") or 0) + 1
        save_promos(promos)

    items_lines = "\n".join(
        f"· {i.get('name','—')} ({i.get('size') or '—'}) × {i.get('qty', 1)}"
        for i in items
    )
    # для менеджера — с категорией и серией, т.к. названия вкусов повторяются в разных линейках
    _by_id = {p.get("id"): p for p in load_products()}
    def _where(i):
        try:
            p = _by_id.get(int(i.get("id")))
        except (TypeError, ValueError):
            p = None
        return " → ".join(x for x in (p.get("category"), p.get("subcategory")) if x) if p else ""
    admin_items_lines = "\n".join(
        f"· {i.get('name','—')} ({i.get('size') or '—'}) × {i.get('qty', 1)}"
        + (f"\n   📁 {_where(i)}" if _where(i) else "")
        for i in items
    )

    delivery_block = delivery_text(delivery)
    if delivery["mode"] == "delivery":
        fee_line = f"Доставка: {fmt_price(delivery['fee']) if delivery['fee'] else 'бесплатно'}\n"
    else:
        fee_line = ""
    loyalty_line = (f"Оплачено баллами: {points_to_spend} б. ({fmt_price(points_discount)}) | "
                    f"Кешбэк после подтверждения: {cashback} б. ({fmt_price(cashback * POINT_VALUE)})\n")

    discount_line = ""
    if discount > 0:
        discount_line = (
            f"Сумма товаров: {fmt_price(subtotal)}\n"
            f"Промокод: {promo.get('code')} (−{fmt_price(discount)})\n"
        )

    if customer_chat_id:
        try:
            bot.send_message(
                customer_chat_id,
                "✅ Заказ оформлен!\n\n"
                f"Номер заказа: SS-{new_id}\n"
                f"{items_lines}\n\n"
                f"{delivery_block}\n\n"
                f"{discount_line}"
                f"{fee_line}"
                f"{loyalty_line}"
                f"Итого: {fmt_price(total)}\n\n"
                "Заказ в обработке. Как только администратор его примет, мы сообщим вам в этом чате."
            )
        except Exception as e:
            log.warning("Не удалось отправить подтверждение покупателю: %s", e)

    admin_text = (
        f"🛒 Новый заказ SS-{new_id}\n\n"
        f"Клиент: {name}\n"
        f"Телефон: {phone}\n"
        + (f"Telegram: @{customer_username}\n" if customer_username else "")
        + f"\n{admin_items_lines}\n\n"
        f"{delivery_block}\n\n"
        f"{discount_line}"
        f"{fee_line}"
        f"{loyalty_line}"
        f"Итого: {fmt_price(total)}\n"
        + (f"\nКомментарий: {comment}\n" if comment else "")
        + "\nТовар спишется со склада после нажатия «Принять»."
    )
    kb = order_keyboard(new_id)
    for admin_id in ADMIN_CHAT_IDS:
        try:
            bot.send_message(admin_id, admin_text, reply_markup=kb)
        except Exception as e:
            log.warning("Не удалось уведомить администратора %s: %s", admin_id, e)

    return jsonify({"ok": True, "order_id": new_id, "total": total, "points_spent": points_to_spend,
                    "points_discount": points_discount, "cashback": cashback, "points_balance": new_balance,
                    "raffle": _raffle_preview_safe(goods_total - points_discount)}), 201


@app.route("/api/promo/check", methods=["POST"])
def check_promo():
    """Проверка промокода из корзины (до оформления заказа)."""
    data = request.get_json(force=True, silent=True) or {}
    code = (data.get("code") or "").strip()
    try:
        subtotal = int(float(data.get("subtotal") or 0))
    except (TypeError, ValueError):
        subtotal = 0
    tg_user = data.get("tg_user") or {}
    try:
        customer_chat_id = int(tg_user.get("id")) if tg_user.get("id") else None
    except (TypeError, ValueError):
        customer_chat_id = None
    if not code:
        abort(400, description="Введите промокод")

    promo = find_promo_by_code(code)
    err = validate_promo_for_use(promo, subtotal, customer_chat_id)
    if err:
        abort(400, description=err)

    discount = compute_promo_discount(promo, subtotal)
    return jsonify({
        "ok": True,
        "code": promo.get("code"),
        "type": promo.get("type"),
        "value": promo.get("value"),
        "discount": discount,
        "new_total": subtotal - discount,
    })


@app.route("/api/orders", methods=["GET"])
def customer_orders():
    """История заказов покупателя (по его Telegram ID)."""
    try:
        tg_id = int(request.args.get("tg_id", ""))
    except (TypeError, ValueError):
        abort(400, description="Некорректный tg_id")
    orders = load_orders()
    mine = [o for o in orders if o.get("customer_chat_id") == tg_id]
    mine.sort(key=lambda o: o.get("id", 0), reverse=True)
    return jsonify(mine)


@app.route("/api/orders/<int:oid>/cancel", methods=["POST"])
@locked
def customer_cancel_order(oid):
    """Покупатель отменяет свой заказ, если он ещё не взят в обработку."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        tg_id = int(data.get("tg_id"))
    except (TypeError, ValueError):
        abort(400, description="Некорректный tg_id")

    orders = load_orders()
    order = next((o for o in orders if o.get("id") == oid), None)
    if not order:
        abort(404, description="Заказ не найден")
    if order.get("customer_chat_id") != tg_id:
        abort(403, description="Это не ваш заказ")
    if order.get("status") != "new":
        abort(400, description="Заказ уже обработан — отмена недоступна")

    err = apply_order_status(order, "cancelled")   # вернёт баллы, товар на склад (если был списан)
    if err:
        abort(400, description=err)
    save_orders(orders)

    for admin_id in ADMIN_CHAT_IDS:
        try:
            bot.send_message(admin_id, f"❌ Клиент отменил заказ SS-{oid}")
        except Exception as e:
            log.warning("Не удалось уведомить администратора %s: %s", admin_id, e)

    return jsonify(order)


@app.route("/api/question", methods=["POST"])
@locked
def create_question():
    data = request.get_json(force=True, silent=True) or {}

    question = (data.get("question") or "").strip()
    product_name = (data.get("product_name") or "").strip()
    try:
        product_id = int(data.get("product_id"))
    except (TypeError, ValueError):
        product_id = None

    if not question:
        abort(400, description="Введите вопрос")

    tg_user = data.get("tg_user") or {}
    try:
        customer_chat_id = int(tg_user.get("id")) if tg_user.get("id") else None
    except (TypeError, ValueError):
        customer_chat_id = None
    customer_username = (tg_user.get("username") or "").strip() or None

    questions = load_questions()
    new_id = (max([q.get("id", 0) for q in questions], default=0) + 1)
    entry = {
        "id": new_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "product_id": product_id,
        "product_name": product_name,
        "question": question,
        "customer_chat_id": customer_chat_id,
        "customer_username": customer_username,
        "status": "new",
        "messages": [],
    }
    questions.append(entry)
    save_questions(questions)

    if customer_chat_id:
        try:
            bot.send_message(
                customer_chat_id,
                "✅ Ваш вопрос отправлен администратору.\n\n"
                f"Товар: {product_name}\n"
                f"Вопрос: {question}\n\n"
                f"Мы ответим вам в этом чате. Срочный вопрос — пишите менеджеру {CONTACT_TEXT}."
            )
        except Exception as e:
            log.warning("Не удалось отправить подтверждение по вопросу: %s", e)

    admin_text = (
        f"❓ Новый вопрос по товару «{product_name}»\n\n"
        + (f"От: @{customer_username}\n\n" if customer_username else "\n")
        + f"{question}\n\n"
        "Откройте панель администратора (вкладка «Вопросы»), чтобы ответить клиенту."
    )
    for admin_id in ADMIN_CHAT_IDS:
        try:
            bot.send_message(admin_id, admin_text)
        except Exception as e:
            log.warning("Не удалось уведомить администратора %s: %s", admin_id, e)

    return jsonify({"ok": True, "question_id": new_id}), 201


@app.route("/uploads/<path:filename>", methods=["GET"])
def uploaded_file(filename):
    # фото лежат в базе; имена — uuid, содержимое не меняется, кэшируем надолго
    with DocSession() as db:
        img = db.get(StoredImage, filename)
        if img is None:
            abort(404)
        resp = Response(img.data, mimetype=img.content_type)
    resp.headers["Cache-Control"] = "public, max-age=2592000, immutable"
    resp.set_etag(filename)
    return resp.make_conditional(request)


@app.route("/admin", methods=["GET"])
def admin_page():
    return send_from_directory(APP_DIR, "admin.html")


@app.route("/brand/<path:filename>", methods=["GET"])
def brand_file(filename):
    resp = send_from_directory(os.path.join(APP_DIR, "brand"), filename)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/healthz", methods=["GET"])
def healthz():
    return {"status": "ok"}


# --- Admin API -------------------------------------------------------

@app.route("/api/admin/login", methods=["POST"])
def admin_login():
    require_admin()
    return jsonify({"ok": True})


@app.route("/api/admin/products", methods=["GET"])
def admin_get_products():
    require_admin()
    return jsonify(load_products())


@app.route("/api/admin/products", methods=["POST"])
@locked
def admin_create_product():
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    items = load_products()
    new_id = (max([p.get("id", 0) for p in items], default=0) + 1)
    sizes_raw = data.get("sizes", "")
    sizes = [s.strip() for s in sizes_raw.split(",") if s.strip()] if isinstance(sizes_raw, str) else (sizes_raw or [])
    try:
        price = int(float(data.get("price") or 0))
    except (TypeError, ValueError):
        price = 0
    images = sanitize_images(data.get("images") if "images" in data else data.get("image"))
    product = {
        "id": new_id,
        "name": (data.get("name") or "").strip(),
        "category": (data.get("category") or "").strip(),
        "subcategory": (data.get("subcategory") or "").strip(),
        "price": price,
        "old_price": sanitize_old_price(data.get("old_price")),
        "badge": sanitize_badge(data.get("badge")),
        "sizes": sizes or ["Стандарт"],
        "swatch": int(data.get("swatch") or 0) % 6,
        "desc": (data.get("desc") or "").strip(),
        "images": images,
        "image": images[0] if images else None,
        "stock": sanitize_stock(data.get("stock")),
    }
    items.append(product)
    save_products(items)
    return jsonify(product), 201


@app.route("/api/admin/products/<int:pid>", methods=["PUT"])
@locked
def admin_update_product(pid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    items = load_products()
    for p in items:
        if p.get("id") == pid:
            if "name" in data:
                p["name"] = (data.get("name") or "").strip()
            if "category" in data:
                p["category"] = (data.get("category") or "").strip()
            if "subcategory" in data:
                p["subcategory"] = (data.get("subcategory") or "").strip()
            if "price" in data:
                try:
                    p["price"] = int(float(data.get("price") or 0))
                except (TypeError, ValueError):
                    pass
            if "old_price" in data:
                p["old_price"] = sanitize_old_price(data.get("old_price"))
            if "badge" in data:
                p["badge"] = sanitize_badge(data.get("badge"))
            if "sizes" in data:
                sizes_raw = data.get("sizes", "")
                p["sizes"] = [s.strip() for s in sizes_raw.split(",") if s.strip()] if isinstance(sizes_raw, str) else (sizes_raw or p["sizes"])
            if "stock" in data:
                p["stock"] = sanitize_stock(data.get("stock"))
            if "desc" in data:
                p["desc"] = (data.get("desc") or "").strip()
            if "swatch" in data:
                p["swatch"] = int(data.get("swatch") or 0) % 6
            old_imgs = list(p.get("images") or [])
            if "images" in data:
                images = sanitize_images(data.get("images"))
                p["images"] = images
                p["image"] = images[0] if images else None
            elif "image" in data:
                images = sanitize_images(data.get("image"))
                p["images"] = images
                p["image"] = images[0] if images else None
            save_products(items)
            purge_unused_images(set(old_imgs) - set(p.get("images") or []))
            return jsonify(p)
    abort(404, description="Товар не найден")


@app.route("/api/admin/products/<int:pid>", methods=["DELETE"])
@locked
def admin_delete_product(pid):
    require_admin()
    items = load_products()
    new_items = [p for p in items if p.get("id") != pid]
    if len(new_items) == len(items):
        abort(404, description="Товар не найден")
    removed = next((p for p in items if p.get("id") == pid), {})
    save_products(new_items)
    purge_unused_images(removed.get("images") or [])
    return jsonify({"ok": True})


@app.route("/api/admin/upload", methods=["POST"])
def admin_upload():
    require_admin()
    file = request.files.get("file")
    if not file or not file.filename:
        abort(400, description="Файл не передан")
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXT:
        abort(400, description="Недопустимый формат файла")
    data, content_type, ext = prepare_image(file.read(), ext)
    filename = f"{uuid.uuid4().hex}{ext}"
    with DocSession() as db:
        try:
            db.add(StoredImage(filename=filename, content_type=content_type, data=data))
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Не удалось сохранить фото в базе")
            return jsonify({"error": "Не удалось сохранить фото"}), 500
    return jsonify({"url": f"/uploads/{filename}"}), 201


@app.route("/api/admin/promos", methods=["GET"])
def admin_get_promos():
    require_admin()
    promos = load_promos()
    promos.sort(key=lambda p: p.get("id", 0), reverse=True)
    return jsonify(promos)


@app.route("/api/admin/promos", methods=["POST"])
@locked
def admin_create_promo():
    require_admin()
    data = request.get_json(force=True, silent=True) or {}

    code = (data.get("code") or "").strip().upper()
    if not code:
        abort(400, description="Укажите код промокода")

    promo_type = (data.get("type") or "").strip().lower()
    if promo_type not in ALLOWED_PROMO_TYPES:
        abort(400, description="Некорректный тип скидки")

    try:
        value = float(data.get("value"))
    except (TypeError, ValueError):
        abort(400, description="Укажите значение скидки")
    if value <= 0:
        abort(400, description="Значение скидки должно быть больше нуля")
    if promo_type == "percent" and value > 100:
        abort(400, description="Скидка в процентах не может быть больше 100")

    promos = load_promos()
    if any(p.get("code") == code for p in promos):
        abort(400, description="Такой промокод уже существует")

    new_id = (max([p.get("id", 0) for p in promos], default=0) + 1)
    promo = {
        "id": new_id,
        "code": code,
        "type": promo_type,
        "value": value,
        "active": bool(data.get("active", True)),
        "max_uses": sanitize_positive_int(data.get("max_uses")),
        "used_count": 0,
        "min_total": sanitize_positive_int(data.get("min_total")),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    promos.append(promo)
    save_promos(promos)
    return jsonify(promo), 201


@app.route("/api/admin/promos/<int:pid>", methods=["PUT"])
@locked
def admin_update_promo(pid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    promos = load_promos()
    for p in promos:
        if p.get("id") == pid:
            if "code" in data:
                code = (data.get("code") or "").strip().upper()
                if not code:
                    abort(400, description="Укажите код промокода")
                if any(o.get("code") == code and o.get("id") != pid for o in promos):
                    abort(400, description="Такой промокод уже существует")
                p["code"] = code
            if "type" in data:
                promo_type = (data.get("type") or "").strip().lower()
                if promo_type not in ALLOWED_PROMO_TYPES:
                    abort(400, description="Некорректный тип скидки")
                p["type"] = promo_type
            if "value" in data:
                try:
                    value = float(data.get("value"))
                except (TypeError, ValueError):
                    abort(400, description="Укажите значение скидки")
                if value <= 0:
                    abort(400, description="Значение скидки должно быть больше нуля")
                if p.get("type") == "percent" and value > 100:
                    abort(400, description="Скидка в процентах не может быть больше 100")
                p["value"] = value
            if "active" in data:
                p["active"] = bool(data.get("active"))
            if "max_uses" in data:
                p["max_uses"] = sanitize_positive_int(data.get("max_uses"))
            if "min_total" in data:
                p["min_total"] = sanitize_positive_int(data.get("min_total"))
            save_promos(promos)
            return jsonify(p)
    abort(404, description="Промокод не найден")


@app.route("/api/admin/promos/<int:pid>", methods=["DELETE"])
@locked
def admin_delete_promo(pid):
    require_admin()
    promos = load_promos()
    new_promos = [p for p in promos if p.get("id") != pid]
    if len(new_promos) == len(promos):
        abort(404, description="Промокод не найден")
    save_promos(new_promos)
    return jsonify({"ok": True})


@app.route("/api/admin/orders", methods=["GET"])
def admin_get_orders():
    require_admin()
    orders = load_orders()
    orders.sort(key=lambda o: o.get("id", 0), reverse=True)
    return jsonify(orders)


@app.route("/api/admin/orders/<int:oid>/status", methods=["PUT"])
@locked
def admin_update_order_status(oid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    status = (data.get("status") or "").strip()
    if status not in ALL_STATUSES:
        abort(400, description="Некорректный статус")
    orders = load_orders()
    for o in orders:
        if o.get("id") == oid:
            err = apply_order_status(o, status)   # склад и баллы следуют за статусом
            if err:
                abort(400, description=err)
            save_orders(orders)
            return jsonify(o)
    abort(404, description="Заказ не найден")


@app.route("/api/admin/orders/<int:oid>/message", methods=["POST"])
@locked
def admin_message_customer(oid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        abort(400, description="Введите текст сообщения")

    orders = load_orders()
    order = next((o for o in orders if o.get("id") == oid), None)
    if not order:
        abort(404, description="Заказ не найден")

    chat_id = order.get("customer_chat_id")
    if not chat_id:
        abort(400, description="У этого заказа нет чата с покупателем в Telegram")

    try:
        bot.send_message(
            chat_id,
            f"💬 Сообщение от STREET SHOP по заказу SS-{oid}:\n\n{text}"
        )
    except Exception as e:
        abort(400, description=f"Не удалось отправить сообщение: {e}")

    order.setdefault("messages", []).append({
        "text": text,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    if order.get("status") == "new":
        order["status"] = "contacted"
    save_orders(orders)
    return jsonify(order)


# --- Управление баллами покупателей (админка) -----------------------------

def _loyalty_customers():
    """Покупатели с балансом + данные из их заказов (имя, @username, резерв баллов)."""
    with DocSession() as db:
        rows = [(u.telegram_id, int(u.points_balance or 0), float(u.total_spent or 0), u.created_at)
                for u in db.query(LoyaltyUser).all()]
    info = {}
    for o in sorted(load_orders(), key=lambda x: x.get("id", 0)):
        tg = o.get("customer_chat_id")
        if not tg:
            continue
        d = info.setdefault(tg, {"orders": 0, "reserved": 0, "name": "", "username": "", "phone": "", "last_order": None})
        d["orders"] += 1
        d["name"] = o.get("name") or d["name"]
        d["username"] = o.get("customer_username") or d["username"]
        d["phone"] = o.get("phone") or d["phone"]
        d["last_order"] = o.get("created_at") or d["last_order"]
        if o.get("status") in PENDING_STATUSES and o.get("loyalty_applied"):
            d["reserved"] += int(o.get("points_spent") or 0)
    out = []
    for tg, bal, spent, created in rows:
        d = info.get(tg, {})
        if not bal and not d:        # открыл магазин, но баллов и заказов нет — не показываем
            continue
        out.append({
            "telegram_id": tg, "points_balance": bal, "total_spent": round(spent, 2),
            "name": d.get("name", ""), "username": d.get("username", ""), "phone": d.get("phone", ""),
            "orders": d.get("orders", 0), "reserved": d.get("reserved", 0),
            "last_order": d.get("last_order"),
        })
    out.sort(key=lambda c: (-c["points_balance"], -c["orders"]))
    return out


@app.route("/api/admin/loyalty", methods=["GET"])
def admin_get_loyalty():
    require_admin()
    customers = _loyalty_customers()
    return jsonify({
        "customers": customers,
        "point_value": POINT_VALUE,
        "total_points": sum(c["points_balance"] for c in customers),
        "with_points": sum(1 for c in customers if c["points_balance"] > 0),
    })


@app.route("/api/admin/loyalty/<int:tg_id>/history", methods=["GET"])
def admin_loyalty_history(tg_id):
    require_admin()
    with DocSession() as db:
        rows = (db.query(LoyaltyLog).filter(LoyaltyLog.telegram_id == tg_id)
                .order_by(LoyaltyLog.id.desc()).limit(60).all())
        return jsonify([{
            "id": r.id, "delta": r.delta, "balance_after": r.balance_after, "kind": r.kind,
            "note": r.note or "", "at": r.created_at.isoformat() if r.created_at else None,
        } for r in rows])


@app.route("/api/admin/loyalty/<int:tg_id>/adjust", methods=["POST"])
def admin_loyalty_adjust(tg_id):
    """Начислить / списать / установить / обнулить баллы покупателя."""
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    action = (data.get("action") or "").strip()
    if action not in ("add", "subtract", "set", "reset"):
        abort(400, description="Некорректное действие")
    note = (data.get("note") or "").strip()[:200]

    amount = 0
    if action != "reset":
        try:
            amount = int(float(data.get("amount")))
        except (TypeError, ValueError):
            abort(400, description="Укажите количество баллов целым числом")
        if amount < 0 or (amount == 0 and action != "set"):
            abort(400, description="Количество баллов должно быть больше нуля")
        if amount > MAX_ADMIN_POINTS:
            abort(400, description="Слишком большое значение")

    try:
        old, new = loyalty_admin_adjust(tg_id, action, amount, note or "Корректировка администратором")
    except Exception:
        log.exception("Не удалось изменить баланс баллов")
        return jsonify({"error": "Не удалось изменить баланс, попробуйте ещё раз"}), 500

    delta = new - old
    notified = False
    if delta and data.get("notify"):
        if delta > 0:
            text = f"🎁 Вам начислено {delta} б. Баланс: {new} б."
        else:
            text = f"ℹ️ С вашего баланса списано {-delta} б. Баланс: {new} б."
        if note:
            text += f"\nПричина: {note}"
        try:
            bot.send_message(tg_id, text)
            notified = True
        except Exception as e:
            log.warning("Не удалось уведомить покупателя %s: %s", tg_id, e)

    return jsonify({"ok": True, "telegram_id": tg_id, "old_balance": old, "points_balance": new,
                    "delta": delta, "notified": notified})


@app.route("/api/admin/questions", methods=["GET"])
def admin_get_questions():
    require_admin()
    questions = load_questions()
    questions.sort(key=lambda q: q.get("id", 0), reverse=True)
    return jsonify(questions)


@app.route("/api/admin/questions/<int:qid>/message", methods=["POST"])
@locked
def admin_message_question(qid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        abort(400, description="Введите текст ответа")

    questions = load_questions()
    q = next((x for x in questions if x.get("id") == qid), None)
    if not q:
        abort(404, description="Вопрос не найден")

    chat_id = q.get("customer_chat_id")
    if not chat_id:
        abort(400, description="У этого вопроса нет чата с покупателем в Telegram")

    try:
        bot.send_message(
            chat_id,
            f"💬 Ответ от STREET SHOP по товару «{q.get('product_name','')}»:\n\n{text}"
        )
    except Exception as e:
        abort(400, description=f"Не удалось отправить ответ: {e}")

    q.setdefault("messages", []).append({
        "text": text,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    q["status"] = "answered"
    save_questions(questions)
    return jsonify(q)


# =====================================================================
#  РОЗЫГРЫШ: билеты за покупки, управление из админки, случайный выбор победителей
# =====================================================================
# Как это работает:
#   • в админке создаётся розыгрыш: призы, сумма заказа для билета, даты начала и конца;
#   • когда администратор ПРИНИМАЕТ заказ, покупателю автоматически выдаются билеты
#     (отменили/отклонили заказ — билеты аннулируются, вернули в «принят» — оживают);
#   • в день розыгрыша победители выбираются случайно (secrets.SystemRandom — криптографический ГСЧ),
#     победители и участники получают уведомления в Telegram.

RAFFLE_MODES = {"per_order", "per_step"}
RAFFLE_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
RAFFLE_RESULTS_VISIBLE_DAYS = 14          # сколько дней итоги висят в магазине после розыгрыша
SHOP_TZ = timezone(timedelta(hours=int(_env_float("SHOP_TZ_OFFSET", 3))))   # по умолчанию МСК (UTC+3)
_SYS_RANDOM = secrets.SystemRandom()


def _now_utc():
    return datetime.now(timezone.utc)


def _parse_iso(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def _fmt_dt(iso):
    d = _parse_iso(iso)
    if not d:
        return "—"
    s = d.astimezone(SHOP_TZ).strftime("%d.%m.%Y в %H:%M")
    return s + " (МСК)" if SHOP_TZ.utcoffset(None) == timedelta(hours=3) else s


def load_raffles():
    return _load_docs(Raffle)


def save_raffles(items):
    _save_docs(Raffle, items)


def _find_raffle(raffles, rid):
    return next((r for r in raffles if r.get("id") == rid), None)


def raffle_phase(r, now=None):
    """draft | upcoming | running | ended (срок вышел, победители ещё не выбраны) | finished | cancelled"""
    st = r.get("status")
    if st != "active":
        return st
    now = now or _now_utc()
    start, end = _parse_iso(r.get("start_at")), _parse_iso(r.get("end_at"))
    if start and now < start:
        return "upcoming"
    if end and now >= end:
        return "ended"
    return "running"


# ---------- билеты --------------------------------------------------

def _ticket_dict(t):
    return {
        "id": t.id, "raffle_id": t.raffle_id, "number": t.number, "telegram_id": t.telegram_id,
        "order_id": t.order_id, "source": t.source, "status": t.status, "note": t.note or "",
        "name": t.name or "", "username": t.username or "",
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


def _pkey(t):
    """Ключ участника: Telegram ID, а для билетов без Telegram — имя (ручные билеты за покупки «вживую»)."""
    tg = t["telegram_id"] if isinstance(t, dict) else t.telegram_id
    if tg:
        return f"tg:{tg}"
    nm = (t["name"] if isinstance(t, dict) else t.name) or ""
    return "n:" + nm.strip().lower()


def _next_ticket_number(db, rid):
    return int(db.query(func.max(RaffleTicket.number)).filter(RaffleTicket.raffle_id == rid).scalar() or 0) + 1


def raffle_base_amount(o):
    """Сумма, от которой считаются билеты: товары с учётом промокода, минус оплата баллами (без доставки)."""
    try:
        goods = o.get("goods_total")
        if goods is None:
            goods = (o.get("subtotal") or 0) - (o.get("discount") or 0)
        base = float(goods) - float(o.get("points_discount") or 0)
    except (TypeError, ValueError):
        base = 0.0
    return max(0.0, round(base, 2))


def raffle_tickets_for(r, base):
    """Сколько билетов положено за заказ на сумму base."""
    if base <= 0:
        return 0
    mn = max(0, int(r.get("min_amount") or 0))
    if base + 1e-9 < mn:
        return 0
    if r.get("mode") == "per_step" and mn > 0:
        n = int(base // mn + 1e-9)
        cap = int(r.get("max_tickets_per_order") or 0)
        if cap > 0:
            n = min(n, cap)
        return max(n, 0)
    return 1


def _order_in_window(r, o):
    created = _parse_iso(o.get("created_at"))
    if created is None:
        return True
    start, end = _parse_iso(r.get("start_at")), _parse_iso(r.get("end_at"))
    return (not start or created >= start) and (not end or created <= end)


def _sync_order_for_raffle(db, r, o):
    """Приводит билеты заказа в соответствие со статусом заказа. Возвращает номера НОВЫХ/восстановленных билетов."""
    oid, tg = o.get("id"), o.get("customer_chat_id")
    accepted = o.get("status") in ACCEPTED_STATUSES
    want = raffle_tickets_for(r, raffle_base_amount(o)) if (accepted and _order_in_window(r, o)) else 0
    rows = (db.query(RaffleTicket)
            .filter(RaffleTicket.raffle_id == r["id"], RaffleTicket.order_id == oid, RaffleTicket.source == "order")
            .order_by(RaffleTicket.number).all())
    active = [x for x in rows if x.status == "active"]
    new_numbers = []
    if len(active) < want:
        for x in [x for x in rows if x.status != "active"]:       # заказ вернули в «принят» — оживляем прежние билеты
            if len(active) >= want:
                break
            x.status = "active"
            x.note = f"Заказ SS-{oid}"
            active.append(x)
            new_numbers.append(x.number)
        while len(active) < want:
            t = RaffleTicket(raffle_id=r["id"], number=_next_ticket_number(db, r["id"]), telegram_id=tg,
                             order_id=oid, source="order", status="active", note=f"Заказ SS-{oid}",
                             name=(o.get("name") or "")[:120], username=(o.get("customer_username") or "")[:64])
            db.add(t)
            db.flush()
            active.append(t)
            new_numbers.append(t.number)
    elif len(active) > want:
        for x in sorted(active, key=lambda z: -z.number)[: len(active) - want]:
            x.status = "void"
            x.note = f"Заказ SS-{oid} · аннулирован"
    return sorted(new_numbers)


def _split_tg_text(text, limit=4000):
    """Telegram не принимает сообщения длиннее 4096 символов — режем по строкам (нужно при большом числе призов)."""
    text = str(text)
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts


def _tg_send(chat_id, text, markup=None):
    try:
        chunks = _split_tg_text(text)
        for i, chunk in enumerate(chunks):
            bot.send_message(chat_id, chunk, reply_markup=markup if i == len(chunks) - 1 else None)
    except Exception as e:
        log.warning("Розыгрыш: не удалось отправить сообщение %s: %s", chat_id, e)


def _bg(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


def _broadcast(pairs):
    for chat_id, text in pairs:
        _tg_send(chat_id, text)
        time.sleep(0.06)            # не упираемся в лимиты Telegram (≈30 сообщений/сек)


def _open_app_markup(label="🎁 Открыть розыгрыш"):
    if not BASE_URL:
        return None
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(label, web_app=types.WebAppInfo(url=BASE_URL + "/")))
    return kb


def _plural(n, one, few, many):
    a, b = abs(n) % 100, abs(n) % 10
    if 10 < a < 20:
        return many
    if b == 1:
        return one
    if 2 <= b <= 4:
        return few
    return many


def _notify_tickets(r, tg_id, numbers):
    if not tg_id or not numbers:
        return
    n = len(numbers)
    nums = ", ".join(f"№{x}" for x in numbers)
    text = (f"🎟 Вам начислено {n} {_plural(n, 'билет', 'билета', 'билетов')} в розыгрыше «{r.get('title')}»!\n"
            f"Номера: {nums}\n\n"
            f"Итоги — {_fmt_dt(r.get('end_at'))}. Все ваши билеты — в магазине, раздел «Розыгрыш». Удачи! 🍀")
    _bg(_tg_send, tg_id, text, _open_app_markup())


def raffle_sync_order(o):
    """Вызывается при каждой смене статуса заказа (под DATA_LOCK): выдаёт или аннулирует билеты."""
    if not o.get("id"):
        return
    raffles = [r for r in load_raffles() if r.get("status") == "active"]
    if not raffles:
        return
    notices = []
    with DocSession() as db:
        try:
            for r in raffles:
                nums = _sync_order_for_raffle(db, r, o)
                if nums:
                    notices.append((r, nums))
            db.commit()
        except Exception:
            db.rollback()
            raise
    for r, nums in notices:
        _notify_tickets(r, o.get("customer_chat_id"), nums)


def raffle_preview(base):
    """Сколько билетов получит заказ на сумму base в текущем розыгрыше (для экрана «Заказ оформлен»)."""
    live = [r for r in load_raffles() if raffle_phase(r) in ("running", "upcoming")]
    if not live:
        return None
    r = sorted(live, key=lambda x: x.get("end_at") or "")[0]
    return {"id": r["id"], "title": r.get("title"), "tickets": raffle_tickets_for(r, base)}


def _raffle_preview_safe(base):
    try:
        return raffle_preview(base)
    except Exception:
        log.exception("raffle_preview")
        return None


def raffle_stats(rid):
    with DocSession() as db:
        rows = db.query(RaffleTicket).filter(RaffleTicket.raffle_id == rid).all()
    active = [t for t in rows if t.status == "active"]
    return {"tickets": len(active), "void": len(rows) - len(active),
            "participants": len({_pkey(t) for t in active})}


def _mask_name(name, username=""):
    name = (name or "").strip()
    if name:
        parts = name.split()
        return parts[0] + (f" {parts[1][0].upper()}." if len(parts) > 1 and parts[1] else "")
    if username:
        u = username.lstrip("@")
        return "@" + u[:2] + "•••"
    return "Участник"


def _prize_line(p):
    s = p.get("title") or ""
    if p.get("sum"):
        s += f" — {fmt_price(p['sum'])}"
    return s


def raffle_public(r, tg_id=None):
    st = raffle_stats(r["id"])
    out = {
        "id": r["id"], "title": r.get("title"), "description": r.get("description") or "",
        "phase": raffle_phase(r), "min_amount": int(r.get("min_amount") or 0), "mode": r.get("mode"),
        "max_tickets_per_order": int(r.get("max_tickets_per_order") or 0),
        "start_at": r.get("start_at"), "end_at": r.get("end_at"), "drawn_at": r.get("drawn_at"),
        "prizes": r.get("prizes") or [], "tickets_total": st["tickets"], "participants": st["participants"],
        "my_tickets": [], "winners": [],
    }
    if tg_id:
        with DocSession() as db:
            rows = (db.query(RaffleTicket).filter(RaffleTicket.raffle_id == r["id"], RaffleTicket.telegram_id == tg_id,
                                                  RaffleTicket.status == "active").order_by(RaffleTicket.number).all())
        out["my_tickets"] = [{"number": t.number, "order_id": t.order_id, "source": t.source} for t in rows]
    if r.get("status") == "finished":
        for w in r.get("winners") or []:
            out["winners"].append({
                "place": w.get("place"), "prize": w.get("prize"), "sum": w.get("sum"),
                "ticket_number": w.get("ticket_number"), "name": _mask_name(w.get("name"), w.get("username")),
                "me": bool(tg_id and w.get("telegram_id") == tg_id),
            })
    return out


def raffle_featured(raffles):
    live = [r for r in raffles if r.get("status") == "active"]
    if live:
        return sorted(live, key=lambda x: x.get("end_at") or "")[0]
    limit = _now_utc() - timedelta(days=RAFFLE_RESULTS_VISIBLE_DAYS)
    fin = [r for r in raffles if r.get("status") == "finished" and (_parse_iso(r.get("drawn_at")) or limit) >= limit]
    if fin:
        return sorted(fin, key=lambda x: x.get("drawn_at") or "")[-1]
    return None


# ---------- розыгрыш победителей --------------------------------------

def _winner_entry(prize, t, order, drawn_at):
    return {
        "place": prize["place"], "prize": prize.get("title"), "sum": prize.get("sum"),
        "ticket_id": t["id"] if t else None, "ticket_number": t["number"] if t else None,
        "telegram_id": t["telegram_id"] if t else None,
        "name": (t["name"] if t else "") or (order or {}).get("name") or "",
        "username": (t["username"] if t else "") or (order or {}).get("customer_username") or "",
        "phone": (order or {}).get("phone") or "", "order_id": t["order_id"] if t else None,
        "delivered": False, "drawn_at": drawn_at, "history": [],
    }


def _orders_by_id():
    return {o.get("id"): o for o in load_orders()}


def _active_tickets(rid):
    with DocSession() as db:
        rows = (db.query(RaffleTicket).filter(RaffleTicket.raffle_id == rid, RaffleTicket.status == "active")
                .order_by(RaffleTicket.number).all())
        return [_ticket_dict(t) for t in rows]


def _winner_text(r, w):
    medal = RAFFLE_MEDALS.get(w.get("place"), "🏆")
    return (f"🎉 Поздравляем! Вы выиграли в розыгрыше «{r.get('title')}»!\n\n"
            f"{medal} {w.get('place')} место — {_prize_line(w)}\n"
            f"Ваш выигрышный билет: №{w.get('ticket_number')}\n\n"
            f"Менеджер свяжется с вами в этом чате. Если не дождётесь — напишите {CONTACT_TEXT}.")


def _admin_winner_text(r, winners, title_prefix="🎁 Розыгрыш завершён"):
    lines = [f"{title_prefix}: «{r.get('title')}»", ""]
    for w in winners:
        medal = RAFFLE_MEDALS.get(w.get("place"), "🏆")
        if w.get("ticket_number") is None:
            lines.append(f"{medal} {w.get('place')} место — {_prize_line(w)}: победитель не выбран (мало участников)")
            continue
        who = w.get("name") or "—"
        if w.get("username"):
            who += f" (@{w['username']})"
        extra = f", тел. {w['phone']}" if w.get("phone") else ""
        lines.append(f"{medal} {w.get('place')} место — {_prize_line(w)}\n    билет №{w['ticket_number']} · {who}{extra}")
    return "\n".join(lines)


def _notify_draw_done(r, winners, tickets_pool):
    for w in winners:
        if w.get("telegram_id") and w.get("ticket_number") is not None:
            _bg(_tg_send, w["telegram_id"], _winner_text(r, w))
    admin_text = _admin_winner_text(r, winners)
    for admin_id in ADMIN_CHAT_IDS:
        _bg(_tg_send, admin_id, admin_text)
    if r.get("notify_participants", True):
        won = {w["telegram_id"] for w in winners if w.get("telegram_id")}
        listing = "\n".join(
            f"{RAFFLE_MEDALS.get(w['place'], '🏆')} билет №{w['ticket_number']} — {_mask_name(w.get('name'), w.get('username'))}"
            for w in winners if w.get("ticket_number") is not None)
        text = (f"🎁 Розыгрыш «{r.get('title')}» завершён!\n\nПобедители:\n{listing}\n\n"
                f"Спасибо, что участвовали! Следите за новыми розыгрышами в магазине 🎄")
        targets = {t["telegram_id"] for t in tickets_pool if t.get("telegram_id")} - won
        _bg(_broadcast, [(cid, text) for cid in targets])


@locked
def raffle_draw(rid, auto=False):
    raffles = load_raffles()
    r = _find_raffle(raffles, rid)
    if not r:
        raise LookupError("Розыгрыш не найден")
    if r.get("status") != "active":
        raise ValueError("Розыгрыш не запущен или уже завершён")
    pool = _active_tickets(rid)
    if not pool:
        raise ValueError("Пока нет ни одного билета — разыгрывать нечего")
    orders = _orders_by_id()
    drawn_at = _now_utc().isoformat()
    prizes = sorted(r.get("prizes") or [], key=lambda p: p.get("place", 0))
    remaining = list(pool)
    winners = []
    for prize in prizes:
        if not remaining:
            winners.append(_winner_entry(prize, None, None, drawn_at))
            continue
        t = _SYS_RANDOM.choice(remaining)
        winners.append(_winner_entry(prize, t, orders.get(t["order_id"]), drawn_at))
        if r.get("one_prize_per_user", True):
            key = _pkey(t)
            remaining = [x for x in remaining if _pkey(x) != key]
        else:
            remaining = [x for x in remaining if x["id"] != t["id"]]
    r["winners"] = winners
    r["status"] = "finished"
    r["drawn_at"] = drawn_at
    r["draw_info"] = {"tickets": len(pool), "participants": len({_pkey(t) for t in pool}),
                      "random": "secrets.SystemRandom (os.urandom)", "auto": bool(auto)}
    save_raffles(raffles)
    _notify_draw_done(r, winners, pool)
    return r


@locked
def raffle_reroll(rid, place, reason=""):
    raffles = load_raffles()
    r = _find_raffle(raffles, rid)
    if not r:
        raise LookupError("Розыгрыш не найден")
    if r.get("status") != "finished":
        raise ValueError("Переигрывать можно только завершённый розыгрыш")
    w = next((x for x in r.get("winners") or [] if x.get("place") == place), None)
    if not w:
        raise LookupError("Такого призового места нет")
    others = [x for x in r["winners"] if x is not w and x.get("ticket_number") is not None]
    excluded_users = {_pkey({"telegram_id": w.get("telegram_id"), "name": w.get("name")})} if w.get("ticket_number") is not None else set()
    excluded_tickets = {x.get("ticket_id") for x in others}
    if r.get("one_prize_per_user", True):
        excluded_users |= {_pkey({"telegram_id": x.get("telegram_id"), "name": x.get("name")}) for x in others}
    pool = [t for t in _active_tickets(rid) if t["id"] not in excluded_tickets and _pkey(t) not in excluded_users]
    if not pool:
        raise ValueError("Больше нет подходящих билетов")
    t = _SYS_RANDOM.choice(pool)
    order = _orders_by_id().get(t["order_id"])
    if w.get("ticket_number") is not None:
        w.setdefault("history", []).append({
            "ticket_number": w.get("ticket_number"), "name": w.get("name"), "username": w.get("username"),
            "replaced_at": _now_utc().isoformat(), "reason": (reason or "").strip()[:200]})
    prize = {"place": place, "title": w.get("prize"), "sum": w.get("sum")}
    new = _winner_entry(prize, t, order, _now_utc().isoformat())
    new["history"] = w.get("history", [])
    w.clear()
    w.update(new)
    save_raffles(raffles)
    if w.get("telegram_id"):
        _bg(_tg_send, w["telegram_id"], _winner_text(r, w))
    for admin_id in ADMIN_CHAT_IDS:
        _bg(_tg_send, admin_id, _admin_winner_text(r, [w], "🔁 Новый победитель"))
    return r


@locked
def raffle_tick():
    """Автоматический розыгрыш по таймеру (для розыгрышей с включённым «Провести автоматически»)."""
    for r in load_raffles():
        if r.get("status") == "active" and r.get("auto_draw") and raffle_phase(r) == "ended":
            try:
                raffle_draw(r["id"], auto=True)
                log.info("Розыгрыш %s проведён автоматически", r["id"])
            except Exception as e:
                log.warning("Автоматический розыгрыш %s не удался: %s", r.get("id"), e)


def _raffle_loop():
    while True:
        time.sleep(30)
        try:
            raffle_tick()
        except Exception:
            log.exception("Ошибка фонового розыгрыша")


# ---------- валидация из админки -----------------------------------------

def _to_int(raw, field, lo, hi, default=0):
    if raw in (None, ""):
        return default
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        abort(400, description=f"Некорректное значение поля «{field}»")
    if v < lo or v > hi:
        abort(400, description=f"Поле «{field}» должно быть от {lo} до {hi}")
    return v


def sanitize_raffle(data, existing=None):
    title = (data.get("title") or "").strip()
    if not title:
        abort(400, description="Укажите название розыгрыша")
    if len(title) > 80:
        abort(400, description="Название — не длиннее 80 символов")
    description = (data.get("description") or "").strip()[:1500]
    mode = data.get("mode") or "per_order"
    if mode not in RAFFLE_MODES:
        abort(400, description="Некорректный режим выдачи билетов")
    min_amount = _to_int(data.get("min_amount"), "Сумма заказа для билета", 0, 10_000_000)
    if mode == "per_step" and min_amount <= 0:
        abort(400, description="Для режима «за каждые N ₽» укажите сумму больше нуля")
    cap = _to_int(data.get("max_tickets_per_order"), "Максимум билетов за заказ", 0, 1000)

    start = _parse_iso(data.get("start_at")) if data.get("start_at") else None
    end = _parse_iso(data.get("end_at"))
    if data.get("start_at") and not start:
        abort(400, description="Некорректная дата начала")
    if not end:
        abort(400, description="Укажите дату и время окончания розыгрыша")
    if start and end <= start:
        abort(400, description="Окончание должно быть позже начала")

    prizes_raw = data.get("prizes")
    if not isinstance(prizes_raw, list) or not prizes_raw:
        abort(400, description="Добавьте хотя бы один приз")
    prizes = []
    for i, p in enumerate(prizes_raw, 1):
        ptitle = ((p or {}).get("title") or "").strip()
        if not ptitle:
            abort(400, description=f"Назовите приз №{i}")
        psum = _to_int((p or {}).get("sum"), f"Сумма приза №{i}", 0, 100_000_000, default=0)
        prizes.append({"place": i, "title": ptitle[:100], "sum": psum or None,
                       "description": ((p or {}).get("description") or "").strip()[:200]})

    return {
        "title": title, "description": description, "mode": mode, "min_amount": min_amount,
        "max_tickets_per_order": cap if mode == "per_step" else 0,
        "start_at": start.isoformat() if start else None, "end_at": end.isoformat(),
        "prizes": prizes,
        "auto_draw": bool(data.get("auto_draw", False)),
        "notify_participants": bool(data.get("notify_participants", True)),
        "one_prize_per_user": bool(data.get("one_prize_per_user", True)),
    }


def _admin_raffle_view(r):
    out = dict(r)
    out["phase"] = raffle_phase(r)
    out["stats"] = raffle_stats(r["id"])
    return out


def _raffle_or_404(rid):
    r = _find_raffle(load_raffles(), rid)
    if not r:
        abort(404, description="Розыгрыш не найден")
    return r


def _fail(e):
    abort(400, description=str(e)) if isinstance(e, ValueError) else abort(404, description=str(e))


# ---------- публичный API -------------------------------------------------

@app.route("/api/raffle", methods=["GET"])
def public_raffle():
    """Текущий (или недавно завершённый) розыгрыш + билеты покупателя."""
    try:
        raffle_tick()
    except Exception:
        log.exception("raffle_tick")
    tg_id = None
    try:
        tg_id = int(request.args.get("telegram_id", "")) or None
    except (TypeError, ValueError):
        tg_id = None
    r = raffle_featured(load_raffles())
    return jsonify({"raffle": raffle_public(r, tg_id) if r else None, "server_time": _now_utc().isoformat()})


# ---------- админский API -------------------------------------------------

@app.route("/api/admin/raffles", methods=["GET"])
def admin_get_raffles():
    require_admin()
    raffles = load_raffles()
    raffles.sort(key=lambda r: r.get("id", 0), reverse=True)
    return jsonify({"raffles": [_admin_raffle_view(r) for r in raffles], "server_time": _now_utc().isoformat()})


@app.route("/api/admin/raffles", methods=["POST"])
@locked
def admin_create_raffle():
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    fields = sanitize_raffle(data)
    raffles = load_raffles()
    rid = max([r.get("id", 0) for r in raffles], default=0) + 1
    r = {"id": rid, "status": "draft", "created_at": _now_utc().isoformat(), "winners": [], "drawn_at": None, **fields}
    raffles.append(r)
    save_raffles(raffles)
    return jsonify(_admin_raffle_view(r)), 201


@app.route("/api/admin/raffles/<int:rid>", methods=["PUT"])
@locked
def admin_update_raffle(rid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    raffles = load_raffles()
    r = _find_raffle(raffles, rid)
    if not r:
        abort(404, description="Розыгрыш не найден")
    if r.get("status") in ("finished", "cancelled"):
        # после розыгрыша правила не трогаем — меняем только оформление
        title = (data.get("title") or "").strip()
        if not title:
            abort(400, description="Укажите название розыгрыша")
        r["title"] = title[:80]
        r["description"] = (data.get("description") or "").strip()[:1500]
    else:
        r.update(sanitize_raffle(data))
    save_raffles(raffles)
    return jsonify(_admin_raffle_view(r))


@app.route("/api/admin/raffles/<int:rid>", methods=["DELETE"])
@locked
def admin_delete_raffle(rid):
    require_admin()
    raffles = load_raffles()
    if not _find_raffle(raffles, rid):
        abort(404, description="Розыгрыш не найден")
    save_raffles([r for r in raffles if r.get("id") != rid])
    with DocSession() as db:
        try:
            db.query(RaffleTicket).filter(RaffleTicket.raffle_id == rid).delete()
            db.commit()
        except Exception:
            db.rollback()
            raise
    return "", 204


@app.route("/api/admin/raffles/<int:rid>/status", methods=["POST"])
@locked
def admin_raffle_status(rid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    target = (data.get("status") or "").strip()
    if target not in ("active", "draft", "cancelled"):
        abort(400, description="Некорректный статус")
    raffles = load_raffles()
    r = _find_raffle(raffles, rid)
    if not r:
        abort(404, description="Розыгрыш не найден")
    if r.get("status") == "finished":
        abort(400, description="Розыгрыш уже проведён")
    if target == "active":
        end = _parse_iso(r.get("end_at"))
        if not end or end <= _now_utc():
            abort(400, description="Дата окончания уже прошла — измените её, чтобы запустить розыгрыш")
        other = next((x for x in raffles if x.get("status") == "active" and x.get("id") != rid), None)
        if other:
            abort(400, description=f"Уже идёт розыгрыш «{other.get('title')}». Завершите или остановите его, "
                                   f"затем запускайте новый")
    r["status"] = target
    save_raffles(raffles)
    return jsonify(_admin_raffle_view(r))


@app.route("/api/admin/raffles/<int:rid>/tickets", methods=["GET"])
def admin_raffle_tickets(rid):
    require_admin()
    _raffle_or_404(rid)
    with DocSession() as db:
        rows = (db.query(RaffleTicket).filter(RaffleTicket.raffle_id == rid)
                .order_by(RaffleTicket.number.desc()).limit(5000).all())
        tickets = [_ticket_dict(t) for t in rows]
    people = {}
    for t in tickets:
        if t["status"] != "active":
            continue
        p = people.setdefault(_pkey(t), {"telegram_id": t["telegram_id"], "name": t["name"], "username": t["username"],
                                        "numbers": [], "orders": set()})
        p["numbers"].append(t["number"])
        if t["order_id"]:
            p["orders"].add(t["order_id"])
        p["name"] = p["name"] or t["name"]
        p["username"] = p["username"] or t["username"]
    participants = sorted(({**p, "numbers": sorted(p["numbers"]), "orders": sorted(p["orders"]), "count": len(p["numbers"])}
                           for p in people.values()), key=lambda p: -p["count"])
    return jsonify({"tickets": tickets, "participants": participants})


@app.route("/api/admin/raffles/<int:rid>/tickets", methods=["POST"])
@locked
def admin_raffle_add_tickets(rid):
    """Ручная выдача билетов (покупка «вживую», бонус, компенсация)."""
    require_admin()
    r = _raffle_or_404(rid)
    if r.get("status") in ("finished", "cancelled"):
        abort(400, description="Розыгрыш завершён — билеты выдавать нельзя")
    data = request.get_json(force=True, silent=True) or {}
    count = _to_int(data.get("count"), "Количество билетов", 1, 100, default=1)
    tg = None
    if data.get("telegram_id") not in (None, ""):
        tg = _to_int(data.get("telegram_id"), "Telegram ID", 1, 10**15)
    name = (data.get("name") or "").strip()[:120]
    username = (data.get("username") or "").strip().lstrip("@")[:64]
    if tg and not name:
        for o in sorted(load_orders(), key=lambda x: -x.get("id", 0)):
            if o.get("customer_chat_id") == tg:
                name, username = o.get("name") or "", username or (o.get("customer_username") or "")
                break
    if not name and not tg:
        abort(400, description="Укажите имя участника или его Telegram ID")
    note = (data.get("note") or "").strip()[:200] or "Выдан администратором"
    nums = []
    with DocSession() as db:
        try:
            for _ in range(count):
                t = RaffleTicket(raffle_id=rid, number=_next_ticket_number(db, rid), telegram_id=tg, order_id=None,
                                 source="manual", status="active", note=note, name=name, username=username)
                db.add(t)
                db.flush()
                nums.append(t.number)
            db.commit()
        except Exception:
            db.rollback()
            raise
    if tg and data.get("notify", True):
        _notify_tickets(r, tg, nums)
    return jsonify({"ok": True, "numbers": nums}), 201


@app.route("/api/admin/raffles/<int:rid>/tickets/<int:tid>", methods=["PUT"])
@locked
def admin_raffle_ticket_status(rid, tid):
    require_admin()
    r = _raffle_or_404(rid)
    if r.get("status") == "finished":
        abort(400, description="Розыгрыш уже проведён — билеты менять нельзя")
    data = request.get_json(force=True, silent=True) or {}
    status = data.get("status")
    if status not in ("active", "void"):
        abort(400, description="Некорректный статус билета")
    with DocSession() as db:
        try:
            t = db.query(RaffleTicket).filter(RaffleTicket.id == tid, RaffleTicket.raffle_id == rid).first()
            if not t:
                abort(404, description="Билет не найден")
            t.status = status
            if data.get("note"):
                t.note = str(data["note"]).strip()[:200]
            elif status == "void":
                t.note = ((t.note or "") + " · аннулирован администратором").strip(" ·")[:250]
            db.commit()
            return jsonify(_ticket_dict(t))
        except Exception:
            db.rollback()
            raise


@app.route("/api/admin/raffles/<int:rid>/backfill", methods=["POST"])
@locked
def admin_raffle_backfill(rid):
    """Выдать билеты за уже принятые заказы, оформленные в период розыгрыша (повторный вызов ничего не дублирует)."""
    require_admin()
    r = _raffle_or_404(rid)
    if r.get("status") not in ("draft", "active"):
        abort(400, description="Розыгрыш завершён или отменён")
    issued = 0
    with DocSession() as db:
        try:
            for o in sorted(load_orders(), key=lambda x: x.get("id", 0)):
                if o.get("status") in ACCEPTED_STATUSES:
                    issued += len(_sync_order_for_raffle(db, r, o))
            db.commit()
        except Exception:
            db.rollback()
            raise
    return jsonify({"ok": True, "issued": issued})


@app.route("/api/admin/raffles/<int:rid>/draw", methods=["POST"])
def admin_raffle_draw(rid):
    require_admin()
    try:
        r = raffle_draw(rid)
    except (ValueError, LookupError) as e:
        _fail(e)
    return jsonify(_admin_raffle_view(r))


@app.route("/api/admin/raffles/<int:rid>/reroll", methods=["POST"])
def admin_raffle_reroll(rid):
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    place = _to_int(data.get("place"), "Место", 1, 10, default=0)
    try:
        r = raffle_reroll(rid, place, data.get("reason") or "")
    except (ValueError, LookupError) as e:
        _fail(e)
    return jsonify(_admin_raffle_view(r))


@app.route("/api/admin/raffles/<int:rid>/winners/<int:place>", methods=["PUT"])
@locked
def admin_raffle_winner_flag(rid, place):
    """Отметка «приз выдан»."""
    require_admin()
    data = request.get_json(force=True, silent=True) or {}
    raffles = load_raffles()
    r = _find_raffle(raffles, rid)
    w = next((x for x in (r or {}).get("winners") or [] if x.get("place") == place), None)
    if not w:
        abort(404, description="Победитель не найден")
    w["delivered"] = bool(data.get("delivered"))
    save_raffles(raffles)
    return jsonify(_admin_raffle_view(r))


# ---------- Telegram: /raffle ----------------------------------------------

@bot.message_handler(commands=["raffle", "tickets", "giveaway"])
def cmd_raffle(message: types.Message):
    r = raffle_featured(load_raffles())
    if not r:
        bot.send_message(message.chat.id, "🎁 Сейчас розыгрышей нет. Загляните позже — мы обязательно что-нибудь придумаем!",
                         reply_markup=_open_app_markup("🛍 Открыть магазин"))
        return
    uid = message.from_user.id if message.from_user else None
    pub = raffle_public(r, uid)
    prizes = "\n".join(f"{RAFFLE_MEDALS.get(p['place'], '🏆')} {_prize_line(p)}" for p in pub["prizes"])
    if pub["phase"] == "finished":
        wl = "\n".join(f"{RAFFLE_MEDALS.get(w['place'], '🏆')} билет №{w['ticket_number']} — {w['name']}"
                       for w in pub["winners"] if w.get("ticket_number") is not None)
        text = f"🎁 Итоги розыгрыша «{pub['title']}»\n\n{wl}"
    else:
        rule = (f"За покупку от {fmt_price(pub['min_amount'])} — 1 билет" if pub["mode"] == "per_order"
                else f"1 билет за каждые {fmt_price(pub['min_amount'])} в заказе")
        mine = ", ".join(f"№{t['number']}" for t in pub["my_tickets"]) or "пока нет"
        text = (f"🎁 {pub['title']}\n\n{prizes}\n\n🎟 {rule}\n⏰ Итоги: {_fmt_dt(pub['end_at'])}\n"
                f"Участников: {pub['participants']} · билетов: {pub['tickets_total']}\n\nВаши билеты: {mine}")
    bot.send_message(message.chat.id, text, reply_markup=_open_app_markup())


@app.route(f"/webhook/{BOT_TOKEN}", methods=["POST"])
def webhook():
    if request.headers.get("content-type") != "application/json":
        abort(403)
    update = telebot.types.Update.de_json(request.get_data().decode("utf-8"))
    bot.process_new_updates([update])
    return "OK", 200


@app.errorhandler(400)
@app.errorhandler(401)
@app.errorhandler(403)
@app.errorhandler(404)
def handle_api_errors(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": getattr(err, "description", str(err))}), err.code
    return err


def setup_webhook():
    if not BASE_URL:
        log.warning("WEBHOOK_URL / RENDER_EXTERNAL_URL не заданы — вебхук не установлен.")
        return
    url = f"{BASE_URL}/webhook/{BOT_TOKEN}"
    bot.remove_webhook()
    bot.set_webhook(url=url, allowed_updates=["message", "callback_query"])
    log.info("Webhook установлен: %s", url)


setup_webhook()
setup_bot_profile()
threading.Thread(target=_raffle_loop, daemon=True).start()     # авто-розыгрыш по таймеру

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
