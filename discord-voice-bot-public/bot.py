"""Discord-бот, который просто сидит в голосовом канале.

Запуск:  python bot.py  (или start.bat)
Настройки: файл .env (см. .env.example и README.md)
"""

import asyncio
import io
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

try:  # Pillow нужен только для картинки-карточки; без него бот работает, /stats шлёт только текст.
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover - зависит от окружения
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent

log = logging.getLogger("voice-sitter")

WATCHDOG_INTERVAL = 10.0  # как часто проверяем, что бот всё ещё в канале
RECONNECT_DELAY = 5.0     # пауза перед возвратом после кика
MOVE_BACK_DELAY = 1.0     # пауза перед возвратом после перемещения в другой канал
VOICE_TIMEOUT = 25.0      # таймаут подключения к голосовому каналу
CONNECTION_RETRY_DELAY = 3.0  # пауза перед новой попыткой, если пропал интернет/связь с Discord

PRESENCE_NOT_IN_VOICE = "не в войсе"
PRESENCE_MAX_LEN = 128    # ограничение Discord на текст статуса
PRESENCE_REFRESH_INTERVAL = 60.0  # как часто обновляем статус со временем и сохраняем статистику
CONNECT_FAILURE_NOTIFY_AFTER = 300.0  # через сколько секунд неудач сообщить в ЛС (5 минут)
STATS_PATH = BASE_DIR / "stats.json"  # статистика времени в голосовом канале
LOG_PATH = BASE_DIR / "bot.log"  # файл с историей работы бота
LOG_MAX_BYTES = 1_000_000  # ~1 МБ на файл; старые хранятся как bot.log.1 ... bot.log.3
LOG_BACKUP_COUNT = 3
DEFAULT_DAILY_SUMMARY_TIME = (23, 50)  # во сколько по местному времени присылать итоги дня
STATS_CARD_FILENAME = "stats.png"  # имя PNG-карточки в сообщении /stats
CARD_WIDTH = 1000
CARD_HEIGHT = 580
CARD_SCALE = 2  # рисуем в 2× и уменьшаем — так скругления и линии гладкие
CARD_CHART_DAYS = 14  # сколько дней показывать на графике
CARD_THEME_CHOICES = ("auto", "default", "new_year", "halloween")  # темы карточки
DEFAULT_CARD_THEME = "auto"  # auto — новогодняя/хэллоуинская включаются сами по дате
TOP_LIMIT = 10  # сколько участников показывать в /top

# Слэш-команды достаточно зарегистрировать один раз за запуск процесса:
# при переподключении после обрыва интернета повторно их не отправляем.
_commands_synced = False

FALSE_VALUES = {"0", "false", "no", "off", "нет", "выкл"}


class ConfigError(RuntimeError):
    """Ошибка в настройках (.env)."""


class SetupError(RuntimeError):
    """Понятная ошибка настройки, которую показываем без трейсбека."""


def format_duration(seconds: float) -> str:
    """Секунды -> «2 д 3 ч 15 мин» / «5 мин 12 с» / «42 с»."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days} д {hours} ч {minutes} мин"
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин {secs} с"
    return f"{secs} с"


def format_short_duration(seconds: float) -> str:
    """Секунды -> «2 д 3 ч» / «3 ч 15 мин» / «5 мин» / «42 с» (для статуса и уведомлений)."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин"
    return f"{total} с"


def _plural_days(n: int) -> str:
    """1 день / 2 дня / 5 дней."""
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return "дня"
    return "дней"


TOP_MEDALS = ("🥇", "🥈", "🥉")
TOP_RANK_TITLES = ("👑 Легенда войса", "💫 Душа компании", "🌟 Надёжный напарник")


def top_achievements(rank: int, seconds: float) -> list[str]:
    """Ачивки участника за неделю: призовое место и набранные часы."""
    tags: list[str] = []
    if 0 <= rank < len(TOP_RANK_TITLES):
        tags.append(TOP_RANK_TITLES[rank])
    hours = max(0.0, seconds) / 3600.0
    if hours >= 10:
        tags.append("🔥 10+ часов")
    elif hours >= 5:
        tags.append("⚡ 5+ часов")
    elif hours >= 1:
        tags.append("✨ 1+ час")
    return tags


def week_bounds(now_local: datetime) -> tuple[datetime, datetime]:
    """Границы текущей недели (пн–вс): понедельник 00:00 и следующий понедельник 00:00."""
    monday = (now_local - timedelta(days=now_local.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return monday, monday + timedelta(days=7)


def format_top_countdown(now_local: datetime) -> str:
    """Сколько осталось до обновления топа (понедельник 00:00): «3 д 4 ч»."""
    _, next_monday = week_bounds(now_local)
    total_minutes = max(0, int((next_monday - now_local).total_seconds() // 60))
    days, rem = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem, 60)
    if days:
        return f"{days} д {hours} ч" if hours else f"{days} д"
    if hours:
        return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"
    if minutes:
        return f"{minutes} мин"
    return "меньше минуты"


class VoiceStats:
    """Статистика времени бота в целевом канале и времени участников вместе с ботом."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.total_seconds: float = 0.0
        self.days: dict[str, float] = {}
        self.last_summary_date: Optional[str] = None  # за какой день уже отправили итоги в ЛС
        # user_id (строка) -> {"name": str, "days": {"YYYY-MM-DD": секунды}}
        self.participants: dict[str, dict] = {}
        self._load()

    @staticmethod
    def _parse_participants(raw: object) -> dict[str, dict]:
        participants: dict[str, dict] = {}
        if not isinstance(raw, dict):
            return participants
        for key, entry in raw.items():
            if not isinstance(key, str) or not key.isdigit() or not isinstance(entry, dict):
                continue
            raw_days = entry.get("days")
            if not isinstance(raw_days, dict):
                continue
            days = {
                str(k): max(0.0, float(v))
                for k, v in raw_days.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
            days = {k: v for k, v in days.items() if v > 0}
            if not days:
                continue
            name = entry.get("name")
            clean_name = name.strip()[:100] if isinstance(name, str) and name.strip() else None
            participants[key] = {"name": clean_name or f"Пользователь {key}", "days": days}
        return participants

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
            total = float(data.get("total_seconds", 0.0))
            days = {
                str(k): float(v)
                for k, v in dict(data.get("days", {})).items()
                if isinstance(v, (int, float))
            }
            last_summary = data.get("last_summary_date")
            last_summary_date = last_summary if isinstance(last_summary, str) else None
            participants = self._parse_participants(data.get("participants", {}))
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось прочитать %s (%s) — статистика начнётся заново.", self.path.name, exc)
            return
        self.total_seconds = max(0.0, total)
        self.days = {k: max(0.0, v) for k, v in days.items()}
        self.last_summary_date = last_summary_date
        self.participants = participants

    def save(self) -> None:
        participants: dict[str, dict] = {}
        for uid, entry in sorted(self.participants.items()):
            days = {
                k: round(v, 3)
                for k, v in sorted(entry.get("days", {}).items())
                if v > 0
            }
            if days:
                participants[uid] = {
                    "name": entry.get("name") or f"Пользователь {uid}",
                    "days": days,
                }
        data = {
            "total_seconds": round(self.total_seconds, 3),
            "days": {k: round(v, 3) for k, v in sorted(self.days.items())},
            "last_summary_date": self.last_summary_date,
            "participants": participants,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            log.debug("Не удалось сохранить статистику: %s", exc)

    def add(self, date_key: str, seconds: float) -> None:
        if seconds <= 0:
            return
        self.total_seconds += seconds
        self.days[date_key] = self.days.get(date_key, 0.0) + seconds

    def today(self, date_key: str) -> float:
        return self.days.get(date_key, 0.0)

    def add_participant(
        self, user_id: int | str, date_key: str, seconds: float, name: Optional[str] = None
    ) -> None:
        """Добавить участнику время за день (он сидел в канале вместе с ботом)."""
        if seconds <= 0:
            return
        key = str(user_id)
        clean_name = name.strip()[:100] if isinstance(name, str) and name.strip() else None
        entry = self.participants.get(key)
        if entry is None:
            entry = {"name": clean_name or f"Пользователь {key}", "days": {}}
            self.participants[key] = entry
        elif clean_name:
            entry["name"] = clean_name
        days = entry.setdefault("days", {})
        days[date_key] = days.get(date_key, 0.0) + float(seconds)


def _today_key() -> str:
    return datetime.now().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------- #
# Карточка статистики (PNG через Pillow)
# ---------------------------------------------------------------------- #

_CARD_COLORS = {
    "bg_top": (49, 51, 56, 255),
    "bg_bottom": (30, 31, 34, 255),
    "panel": (25, 26, 30, 255),
    "panel_outline": (62, 64, 72, 255),
    "card_outline": (72, 75, 84, 255),
    "text": (242, 243, 245, 255),
    "label": (185, 190, 198, 255),
    "muted": (148, 155, 164, 255),
    "faint": (108, 114, 124, 255),
    "grid": (47, 49, 56, 255),
    "accent": (88, 101, 242, 255),
    "bar": (78, 90, 194, 255),
    "bar_max": (100, 114, 242, 255),
    "bar_today": (142, 156, 255, 255),
    "green": (87, 242, 135, 255),
    "green_text": (198, 246, 216, 255),
    "green_pill": (28, 54, 42, 255),
    "green_outline": (59, 165, 93, 255),
    "grey_pill": (43, 45, 50, 255),
    "grey_outline": (76, 79, 88, 255),
}

_CARD_THEME_OVERRIDES = {
    "new_year": {
        "bg_top": (35, 43, 64, 255),
        "bg_bottom": (17, 22, 37, 255),
        "panel": (20, 26, 44, 255),
        "panel_outline": (58, 74, 112, 255),
        "card_outline": (82, 102, 150, 255),
        "text": (243, 247, 255, 255),
        "label": (196, 208, 230, 255),
        "muted": (152, 166, 194, 255),
        "faint": (112, 128, 160, 255),
        "grid": (44, 56, 86, 255),
        "accent": (74, 100, 220, 255),
        "bar": (74, 112, 210, 255),
        "bar_max": (102, 148, 246, 255),
        "bar_today": (143, 211, 255, 255),
        "green": (97, 232, 170, 255),
        "green_text": (204, 248, 226, 255),
        "green_pill": (24, 56, 46, 255),
        "green_outline": (66, 168, 112, 255),
        "grey_pill": (38, 46, 64, 255),
        "grey_outline": (78, 92, 122, 255),
    },
    "halloween": {
        "bg_top": (46, 33, 54, 255),
        "bg_bottom": (22, 16, 28, 255),
        "panel": (24, 18, 31, 255),
        "panel_outline": (72, 52, 84, 255),
        "card_outline": (96, 68, 110, 255),
        "text": (248, 242, 250, 255),
        "label": (210, 198, 218, 255),
        "muted": (160, 148, 172, 255),
        "faint": (116, 102, 128, 255),
        "grid": (54, 40, 64, 255),
        "accent": (72, 42, 92, 255),
        "bar": (128, 84, 192, 255),
        "bar_max": (162, 112, 226, 255),
        "bar_today": (247, 153, 72, 255),
        "green": (110, 226, 160, 255),
        "green_text": (206, 246, 222, 255),
        "green_pill": (26, 50, 40, 255),
        "green_outline": (62, 156, 96, 255),
        "grey_pill": (42, 34, 50, 255),
        "grey_outline": (84, 68, 96, 255),
    },
}

_FONT_CANDIDATES = {
    "regular": ("segoeui.ttf", "arial.ttf"),
    "bold": ("segoeuib.ttf", "arialbd.ttf"),
    "light": ("segoeuil.ttf", "segoeui.ttf", "arial.ttf"),
}


def card_theme_for_date(now_local: datetime) -> str:
    """Сезонная тема карточки по дате: Новый год (20.12–14.01), Хэллоуин (20.10–03.11)."""
    month, day = now_local.month, now_local.day
    if (month == 12 and day >= 20) or (month == 1 and day <= 14):
        return "new_year"
    if (month == 10 and day >= 20) or (month == 11 and day <= 3):
        return "halloween"
    return "default"


def resolve_card_theme(theme: Optional[str], now_local: datetime) -> str:
    """Тема карточки: auto — по дате, иначе выбранная явно (неизвестная → default)."""
    value = (theme or "auto").strip().lower()
    if value == "auto":
        return card_theme_for_date(now_local)
    if value in ("default", "new_year", "halloween"):
        return value
    return "default"


@lru_cache(maxsize=128)
def _card_font(kind: str, size: int):
    """Шрифт для карточки: Segoe UI с Windows, иначе Arial, иначе встроенный."""
    if ImageFont is None:
        raise RuntimeError("Pillow не установлен")
    font_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for filename in _FONT_CANDIDATES.get(kind, _FONT_CANDIDATES["regular"]):
        path = font_dir / filename
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # совсем старый Pillow
        return ImageFont.load_default()


def _card_duration_short(seconds: float) -> str:
    """Компактная подпись для графика: «45с», «12м», «3ч 5м»."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}с"
    if total < 3600:
        return f"{total // 60}м"
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    return f"{hours}ч {minutes}м" if minutes else f"{hours}ч"


def stats_chart_series(
    stats: VoiceStats,
    now_local: datetime,
    extra_seconds: float = 0.0,
    days: int = CARD_CHART_DAYS,
) -> list[tuple[str, float]]:
    """Данные для графика: последние `days` дней (включая сегодня), старые → новые."""
    today_key = now_local.strftime("%Y-%m-%d")
    series: list[tuple[str, float]] = []
    for offset in range(days - 1, -1, -1):
        key = (now_local - timedelta(days=offset)).strftime("%Y-%m-%d")
        value = max(0.0, float(stats.days.get(key, 0.0)))
        if key == today_key:
            value += max(0.0, float(extra_seconds))
        series.append((key, value))
    return series


def render_stats_card_png(
    stats: VoiceStats,
    now_local: datetime,
    session_seconds: Optional[float] = None,
    extra_seconds: float = 0.0,
    *,
    chart_days: int = CARD_CHART_DAYS,
    theme: str = DEFAULT_CARD_THEME,
) -> bytes:
    """Нарисовать тёмную карточку статистики с графиком и вернуть PNG (bytes).

    theme: auto (сезонная по дате), default, new_year или halloween.
    """
    if Image is None or ImageDraw is None:
        raise RuntimeError("Pillow не установлен — карточка недоступна")

    scale = CARD_SCALE
    width, height = CARD_WIDTH, CARD_HEIGHT

    def px(value: float) -> int:
        return int(round(value * scale))

    resolved_theme = resolve_card_theme(theme, now_local)
    colors = {**_CARD_COLORS, **_CARD_THEME_OVERRIDES.get(resolved_theme, {})}
    extra = max(0.0, float(extra_seconds))
    series = stats_chart_series(stats, now_local, extra, chart_days)
    today_key = now_local.strftime("%Y-%m-%d")
    today_total = stats.today(today_key) + extra
    all_total = stats.total_seconds + extra

    # Фон: вертикальный градиент, обрезанный по скруглённому прямоугольнику.
    gradient = Image.new("RGB", (1, px(height)))
    gdraw = ImageDraw.Draw(gradient)
    top_rgb, bottom_rgb = colors["bg_top"][:3], colors["bg_bottom"][:3]
    for y in range(px(height)):
        t = y / max(1, px(height) - 1)
        gdraw.point(
            (0, y),
            fill=tuple(int(top_rgb[i] + (bottom_rgb[i] - top_rgb[i]) * t) for i in range(3)),
        )
    background = gradient.resize((px(width), px(height)), Image.Resampling.NEAREST).convert("RGBA")
    mask = Image.new("L", (px(width), px(height)), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, px(width) - 1, px(height) - 1], radius=px(28), fill=255
    )
    image = Image.new("RGBA", (px(width), px(height)), (0, 0, 0, 0))
    image.paste(background, (0, 0), mask)
    draw = ImageDraw.Draw(image)

    # ---- Сезонные украшения (рисуются на фоне, под панелями) --------------

    def _snowflake(cx: float, cy: float, radius: float, color: tuple, width: float = 1.5) -> None:
        for angle in (0, 60, 120):
            rad = math.radians(angle)
            dx, dy = math.cos(rad) * radius, math.sin(rad) * radius
            draw.line(
                [px(cx - dx), px(cy - dy), px(cx + dx), px(cy + dy)],
                fill=color,
                width=max(1, px(width)),
            )
            for sign in (-1, 1):
                bx, by = cx + sign * dx * 0.62, cy + sign * dy * 0.62
                for branch in (-55, 55):
                    brad = math.radians(angle + branch)
                    blen = radius * 0.34
                    draw.line(
                        [px(bx), px(by), px(bx + math.cos(brad) * blen), px(by + math.sin(brad) * blen)],
                        fill=color,
                        width=max(1, px(width * 0.7)),
                    )

    def _bat(cx: float, cy: float, s: float, color: tuple) -> None:
        draw.ellipse(
            [px(cx - 3.2 * s), px(cy - 4.2 * s), px(cx + 3.2 * s), px(cy + 4.2 * s)], fill=color
        )
        draw.polygon(
            [(px(cx - 2.4 * s), px(cy - 3.4 * s)), (px(cx - 1.5 * s), px(cy - 6.4 * s)), (px(cx - 0.1 * s), px(cy - 3.8 * s))],
            fill=color,
        )
        draw.polygon(
            [(px(cx + 2.4 * s), px(cy - 3.4 * s)), (px(cx + 1.5 * s), px(cy - 6.4 * s)), (px(cx + 0.1 * s), px(cy - 3.8 * s))],
            fill=color,
        )
        left = [
            (cx - 2.6 * s, cy - 1.8 * s),
            (cx - 9.0 * s, cy - 5.8 * s),
            (cx - 18.0 * s, cy - 4.6 * s),
            (cx - 13.5 * s, cy - 0.4 * s),
            (cx - 18.0 * s, cy + 4.2 * s),
            (cx - 9.0 * s, cy + 2.6 * s),
            (cx - 3.0 * s, cy + 4.2 * s),
        ]
        right = [(2 * cx - x, y) for x, y in left]
        draw.polygon([(px(x), px(y)) for x, y in left], fill=color)
        draw.polygon([(px(x), px(y)) for x, y in right], fill=color)

    def _gift(x: float, y: float, w: float, h: float, box_color: tuple, ribbon: tuple) -> None:
        draw.rounded_rectangle([px(x), px(y), px(x + w), px(y + h)], radius=px(3), fill=box_color)
        draw.rectangle([px(x + w / 2 - 2), px(y), px(x + w / 2 + 2), px(y + h)], fill=ribbon)
        draw.rectangle([px(x), px(y + h / 2 - 2), px(x + w), px(y + h / 2 + 2)], fill=ribbon)
        draw.ellipse(
            [px(x + w / 2 - 8), px(y - 6), px(x + w / 2 - 1), px(y + 1)],
            outline=ribbon,
            width=max(1, px(1.6)),
        )
        draw.ellipse(
            [px(x + w / 2 + 1), px(y - 6), px(x + w / 2 + 8), px(y + 1)],
            outline=ribbon,
            width=max(1, px(1.6)),
        )

    def _pumpkin(cx: float, cy: float, rx: float = 12.0, ry: float = 9.0) -> None:
        body, rib, stem = (244, 138, 44, 255), (198, 88, 24, 255), (102, 160, 80, 255)
        draw.rounded_rectangle(
            [px(cx - 2.2), px(cy - ry - 5), px(cx + 2.2), px(cy - ry + 1)], radius=px(2), fill=stem
        )
        draw.ellipse([px(cx - rx), px(cy - ry), px(cx + rx), px(cy + ry)], fill=body)
        for k in (0.62, 0.25):
            draw.ellipse(
                [px(cx - rx * k), px(cy - ry), px(cx + rx * k), px(cy + ry)],
                outline=rib,
                width=max(1, px(1.4)),
            )

    if resolved_theme == "new_year":
        snow = (128, 154, 208, 255)
        spot = (226, 239, 255, 255)
        for cx, cy, r in (
            (486, 42, 9), (548, 74, 6), (606, 36, 8), (664, 64, 7),
            (720, 38, 10), (766, 78, 5), (452, 80, 4),
            (24, 306, 6), (976, 262, 7), (975, 486, 5), (22, 482, 4),
        ):
            _snowflake(cx, cy, r, snow)
        for cx, cy, r in (
            (520, 54, 1.8), (586, 78, 1.4), (642, 34, 1.5), (700, 74, 1.8),
            (754, 48, 1.5), (460, 58, 1.4), (814, 62, 1.5), (34, 150, 1.5),
            (966, 178, 1.6), (24, 420, 1.4), (974, 522, 1.5), (34, 540, 1.4),
        ):
            draw.ellipse([px(cx - r), px(cy - r), px(cx + r), px(cy + r)], fill=spot)
        _gift(46, 555, 24, 16, (196, 58, 72, 255), (245, 207, 110, 255))
        _gift(930, 555, 24, 16, (46, 138, 92, 255), (240, 225, 160, 255))
    elif resolved_theme == "halloween":
        bat = (16, 10, 24, 255)
        for cx, cy, s in (
            (520, 50, 1.15), (604, 74, 0.9), (694, 44, 1.25), (756, 80, 0.7), (466, 72, 0.7)
        ):
            _bat(cx, cy, s, bat)
        for cx, cy, r in (
            (470, 34, 1.4), (566, 40, 1.2), (656, 78, 1.3), (738, 60, 1.1), (792, 48, 1.2)
        ):
            draw.ellipse([px(cx - r), px(cy - r), px(cx + r), px(cy + r)], fill=(240, 146, 58, 255))
        _pumpkin(62, 563)
        _pumpkin(938, 563)

    def text(x: float, y: float, value: str, kind: str, size: int, color: tuple, anchor: str = "lm") -> None:
        draw.text((px(x), px(y)), value, font=_card_font(kind, px(size)), fill=color, anchor=anchor)

    def text_w(value: str, kind: str, size: int) -> float:
        return draw.textlength(value, font=_card_font(kind, px(size))) / scale

    # Тонкая рамка по краю карточки.
    draw.rounded_rectangle(
        [px(1), px(1), px(width - 1), px(height - 1)],
        radius=px(27),
        outline=colors["card_outline"],
        width=max(1, px(1)),
    )

    # ---- Шапка: иконка, заголовок, подзаголовок и статус-пилюля ----------
    draw.rounded_rectangle([px(40), px(30), px(90), px(80)], radius=px(14), fill=colors["accent"])
    if resolved_theme == "new_year":
        # Ёлка: звезда, три яруса, ствол и снежок.
        star = []
        for i in range(10):
            ang = math.radians(-90 + i * 36)
            rad = 4.6 if i % 2 == 0 else 2.0
            star.append((px(65 + math.cos(ang) * rad), px(39.5 + math.sin(ang) * rad)))
        draw.polygon(star, fill=(255, 221, 112, 255))
        for (tx, ty), (lx, ly), (rx, ry), green in (
            ((65, 43), (55, 56), (75, 56), (98, 210, 130, 255)),
            ((65, 51), (52, 65), (78, 65), (76, 190, 112, 255)),
            ((65, 59), (48, 74), (82, 74), (56, 170, 98, 255)),
        ):
            draw.polygon([(px(tx), px(ty)), (px(lx), px(ly)), (px(rx), px(ry))], fill=green)
        draw.rounded_rectangle([px(61), px(72), px(69), px(78)], radius=px(1.5), fill=(146, 96, 56, 255))
        for sx, sy, sr in (
            (65, 49, 1.5), (58.5, 61, 1.4), (71.5, 62.5, 1.4), (65, 68, 1.4), (55, 70.5, 1.2), (75, 71.5, 1.2)
        ):
            draw.ellipse([px(sx - sr), px(sy - sr), px(sx + sr), px(sy + sr)], fill=(238, 247, 255, 255))
    elif resolved_theme == "halloween":
        # Тыква с глазами и улыбкой.
        draw.rounded_rectangle([px(62), px(40), px(68), px(48)], radius=px(2), fill=(104, 162, 84, 255))
        draw.ellipse([px(48), px(46), px(82), px(74)], fill=(244, 138, 44, 255))
        for k in (0.62, 0.25):
            draw.ellipse(
                [px(65 - 17 * k), px(46), px(65 + 17 * k), px(74)],
                outline=(202, 92, 26, 255),
                width=max(1, px(1.5)),
            )
        dark = (44, 22, 46, 255)
        draw.polygon([(px(56), px(59)), (px(62), px(56)), (px(61), px(62))], fill=dark)
        draw.polygon([(px(74), px(59)), (px(68), px(56)), (px(69), px(62))], fill=dark)
        draw.arc([px(56), px(54), px(74), px(70)], start=25, end=155, fill=dark, width=max(1, px(2.2)))
    else:
        for bx, bh in ((51, 16), (62, 30), (73, 22)):
            draw.rounded_rectangle(
                [px(bx), px(70 - bh), px(bx + 6), px(70)], radius=px(3), fill=colors["text"]
            )
    text(106, 47, "Статистика в войсе", "bold", 33, colors["text"])
    text(
        106,
        77,
        f"{now_local.strftime('%d.%m.%Y')} · последние {len(series)} {_plural_days(len(series))}",
        "regular",
        16,
        colors["muted"],
    )

    if session_seconds is not None:
        pill_text = f"В войсе · {format_short_duration(session_seconds)}"
        pill_fill, pill_outline = colors["green_pill"], colors["green_outline"]
        pill_text_color, dot_color = colors["green_text"], colors["green"]
    else:
        pill_text = "Не в войсе"
        pill_fill, pill_outline = colors["grey_pill"], colors["grey_outline"]
        pill_text_color, dot_color = colors["label"], colors["muted"]
    pill_font_size = 16
    pill_w = text_w(pill_text, "bold", pill_font_size) + 54
    pill_x1 = 960.0
    pill_x0 = pill_x1 - pill_w
    pill_y0, pill_y1 = 35.0, 71.0
    draw.rounded_rectangle(
        [px(pill_x0), px(pill_y0), px(pill_x1), px(pill_y1)],
        radius=px(18),
        fill=pill_fill,
        outline=pill_outline,
        width=max(1, px(1.5)),
    )
    dot_cy = (pill_y0 + pill_y1) / 2
    draw.ellipse(
        [px(pill_x0 + 14), px(dot_cy - 5), px(pill_x0 + 24), px(dot_cy + 5)], fill=dot_color
    )
    text(pill_x0 + 32, dot_cy, pill_text, "bold", pill_font_size, pill_text_color, anchor="lm")

    # ---- Три плитки с главными цифрами ------------------------------------
    tile_y0, tile_y1 = 106.0, 216.0
    tile_gap = 18.0
    tile_w = (width - 80.0 - 2 * tile_gap) / 3
    if session_seconds is not None:
        now_value, now_color = format_duration(session_seconds), colors["green"]
    else:
        now_value, now_color = "не в войсе", colors["muted"]
    tiles = (
        (f"СЕГОДНЯ · {now_local.strftime('%d.%m')}", format_duration(today_total), colors["text"]),
        ("ЗА ВСЁ ВРЕМЯ", format_duration(all_total), colors["text"]),
        ("СЕЙЧАС В ВОЙСЕ", now_value, now_color),
    )
    for i, (label, value, value_color) in enumerate(tiles):
        x0 = 40.0 + i * (tile_w + tile_gap)
        x1 = x0 + tile_w
        draw.rounded_rectangle(
            [px(x0), px(tile_y0), px(x1), px(tile_y1)],
            radius=px(18),
            fill=colors["panel"],
            outline=colors["panel_outline"],
            width=max(1, px(1.5)),
        )
        text(x0 + 22, tile_y0 + 27, label, "regular", 14, colors["muted"])
        size = 30
        while size > 15 and text_w(value, "bold", size) > tile_w - 44:
            size -= 1
        text(x0 + 22, tile_y0 + 72, value, "bold", size, value_color)

    # ---- Панель с графиком ------------------------------------------------
    panel_x0, panel_x1 = 40.0, 960.0
    panel_y0, panel_y1 = 238.0, 548.0
    draw.rounded_rectangle(
        [px(panel_x0), px(panel_y0), px(panel_x1), px(panel_y1)],
        radius=px(18),
        fill=colors["panel"],
        outline=colors["panel_outline"],
        width=max(1, px(1.5)),
    )
    text(64, 264, "График по дням", "bold", 19, colors["text"])
    max_val = max((v for _, v in series), default=0.0)
    if max_val > 0:
        text(936, 264, f"Максимум: {format_short_duration(max_val)}", "regular", 15, colors["muted"], anchor="rm")

    left, right = 64.0, 936.0
    baseline = 514.0
    plot_h = 178.0
    plot_top = baseline - plot_h
    # Сетка (только когда есть что рисовать)
    if max_val > 0:
        for frac in (0.25, 0.5, 0.75, 1.0):
            gy = baseline - plot_h * frac
            draw.line([px(left), px(gy), px(right), px(gy)], fill=colors["grid"], width=max(1, px(1)))

    count = max(1, len(series))
    slot = (right - left) / count
    bar_w = min(34.0, slot * 0.54)
    for i, (key, value) in enumerate(series):
        cx = left + slot * (i + 0.5)
        is_today = key == today_key
        if value > 0 and max_val > 0:
            bar_h = max(6.0, plot_h * (value / max_val))
            if is_today:
                bar_color = colors["bar_today"]
            elif value >= max_val:
                bar_color = colors["bar_max"]
            else:
                bar_color = colors["bar"]
            draw.rounded_rectangle(
                [px(cx - bar_w / 2), px(baseline - bar_h), px(cx + bar_w / 2), px(baseline)],
                radius=px(min(7.0, bar_h / 2)),
                fill=bar_color,
            )
            text(
                cx,
                baseline - bar_h - 11,
                _card_duration_short(value),
                "regular",
                13,
                colors["text"] if is_today else colors["label"],
                anchor="mm",
            )
        try:
            day = datetime.strptime(key, "%Y-%m-%d")
            day_label = f"{day.day:02d}.{day.month:02d}"
        except ValueError:
            day_label = key
        if is_today:
            text(cx, baseline + 18, day_label, "bold", 14, colors["text"], anchor="mm")
        else:
            text(cx, baseline + 18, day_label, "regular", 14, colors["muted"], anchor="mm")

    if max_val <= 0:
        text(
            (left + right) / 2,
            (plot_top + baseline) / 2,
            "Пока нет данных за этот период",
            "regular",
            17,
            colors["faint"],
            anchor="mm",
        )

    text(
        width / 2,
        564,
        "Считается время, когда бот сидит в целевом голосовом канале",
        "regular",
        12,
        colors["faint"],
        anchor="mm",
    )

    final = image.resize((width, height), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    final.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _env_int(name: str) -> Optional[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    if not raw.isdigit():
        raise ConfigError(f"{name} должен быть числовым ID (только цифры), а сейчас: {raw!r}")
    return int(raw)


def _env_hhmm(name: str, default: tuple[int, int]) -> Optional[tuple[int, int]]:
    """Время в формате ЧЧ:ММ из .env. Пустое значение -> None (выключено)."""
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    if not raw:
        return None
    try:
        hh_str, mm_str = raw.split(":")
        hh, mm = int(hh_str), int(mm_str)
    except ValueError:
        raise ConfigError(
            f"{name} должен быть в формате ЧЧ:ММ (например, 23:50), а сейчас: {raw!r}"
        ) from None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ConfigError(f"{name}: часы должны быть 00-23, минуты 00-59, а сейчас: {raw!r}")
    return hh, mm


def _env_card_theme(name: str, default: str) -> str:
    """Тема карточки статистики из .env: auto / default / new_year / halloween."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value not in CARD_THEME_CHOICES:
        raise ConfigError(
            f"{name}: неизвестная тема {raw!r}. Доступно: {', '.join(CARD_THEME_CHOICES)}"
        )
    return value


@dataclass(frozen=True)
class Config:
    token: str
    guild_id: int
    voice_channel_id: int
    auto_stay: bool = True
    owner_id: Optional[int] = None  # кому слать уведомления в ЛС (OWNER_ID в .env)
    daily_summary_time: Optional[tuple[int, int]] = DEFAULT_DAILY_SUMMARY_TIME  # ЧЧ, ММ (None — выключено)
    card_theme: str = DEFAULT_CARD_THEME  # тема карточки /stats: auto / default / new_year / halloween

    @classmethod
    def from_env(cls) -> "Config":
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if token.lower().startswith("bot "):
            token = token[4:].strip()
        if not token or token == "PASTE_YOUR_BOT_TOKEN_HERE":
            raise ConfigError(
                "Не задан DISCORD_TOKEN. Скопируйте .env.example в .env и вставьте токен бота."
            )

        guild_id = _env_int("GUILD_ID")
        if guild_id is None:
            raise ConfigError("Не задан GUILD_ID. Укажите ID сервера в .env (см. README.md).")

        voice_channel_id = _env_int("VOICE_CHANNEL_ID")
        if voice_channel_id is None:
            raise ConfigError(
                "Не задан VOICE_CHANNEL_ID. Укажите ID голосового канала в .env (см. README.md)."
            )

        owner_id = _env_int("OWNER_ID")
        daily_summary_time = _env_hhmm("DAILY_SUMMARY_TIME", DEFAULT_DAILY_SUMMARY_TIME)
        card_theme = _env_card_theme("CARD_THEME", DEFAULT_CARD_THEME)
        auto_stay = os.getenv("AUTO_STAY", "true").strip().lower() not in FALSE_VALUES
        return cls(
            token=token,
            guild_id=guild_id,
            voice_channel_id=voice_channel_id,
            auto_stay=auto_stay,
            owner_id=owner_id,
            daily_summary_time=daily_summary_time,
            card_theme=card_theme,
        )


async def safe_disconnect(vc: discord.VoiceProtocol) -> None:
    """Отключить голосового клиента, не роняя бота из-за ошибок."""
    try:
        await vc.disconnect(force=True)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        log.debug("disconnect: %s", exc)


@dataclass
class _ParticipantSession:
    """Участник, который прямо сейчас сидит в целевом канале вместе с ботом."""

    name: str
    last: datetime  # до какого момента его время уже записано в статистику


class VoiceSitter(commands.Bot):
    def __init__(self, config: Config) -> None:
        # Нужны только Guilds и Guild Voice States — оба интента не привилегированные.
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True

        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
        )
        self.config = config
        self.target_guild_id: int = config.guild_id
        self.target_channel_id: int = config.voice_channel_id
        self.auto_stay: bool = config.auto_stay
        self.owner_id: Optional[int] = config.owner_id
        self.daily_summary_time: Optional[tuple[int, int]] = config.daily_summary_time
        self.card_theme: str = config.card_theme

        self._voice_lock = asyncio.Lock()
        self._reconnect_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._presence_task: Optional[asyncio.Task] = None
        self._summary_task: Optional[asyncio.Task] = None
        self._ready_once = False

        self._started_at = discord.utils.utcnow()  # для аптайма в /status
        self._voice_since: Optional[datetime] = None  # когда бот сел в целевой канал
        self._stats_last: Optional[datetime] = None  # до какого момента время уже учтено в статистике
        self._presence_text: Optional[str] = None  # последний установленный статус
        # Кто сейчас сидит в целевом канале вместе с ботом: user_id -> сессия учёта.
        self._participant_sessions: dict[int, _ParticipantSession] = {}

        self.stats = VoiceStats(STATS_PATH)

        self._pending_return_notice = False  # сообщили о кике/перемещении и ждём возврата
        self._connect_failed_since: Optional[datetime] = None  # с какого момента не удаётся зайти в канал
        self._connect_failure_notified = False
        self._last_connect_error: Optional[str] = None

    # ------------------------------------------------------------------ #
    # Запуск
    # ------------------------------------------------------------------ #

    async def setup_hook(self) -> None:
        global _commands_synced
        # Регистрируем слэш-команды только на нашем сервере — так они появляются сразу.
        await self.add_cog(VoiceCog(self))
        if _commands_synced:
            return
        guild = discord.Object(id=self.config.guild_id)
        self.tree.copy_global_to(guild=guild)
        try:
            synced = await self.tree.sync(guild=guild)
        except discord.Forbidden as exc:
            raise SetupError(
                f"Не удалось зарегистрировать команды на сервере {self.config.guild_id}. "
                "Проверьте GUILD_ID и что бот приглашён на этот сервер."
            ) from exc
        _commands_synced = True
        log.info(
            "Слэш-команды зарегистрированы на сервере %s: %s",
            self.config.guild_id,
            ", ".join(f"/{cmd.name}" for cmd in synced),
        )

    async def on_ready(self) -> None:
        if self._ready_once:
            return
        self._ready_once = True

        user = self.user
        log.info("Бот вошёл в аккаунт: %s (ID: %s)", user, user.id if user else "?")

        if self._watchdog_task is None:
            self._watchdog_task = asyncio.create_task(self._watchdog(), name="voice-watchdog")
        if self._presence_task is None:
            self._presence_task = asyncio.create_task(self._presence_loop(), name="presence-loop")
        if (
            self._summary_task is None
            and self.owner_id is not None
            and self.daily_summary_time is not None
        ):
            self._summary_task = asyncio.create_task(
                self._daily_summary_loop(), name="daily-summary"
            )

        ok, message = await self.ensure_in_voice()
        if ok:
            log.info("Голос: %s", message)
        else:
            log.warning("Не удалось зайти в голосовой канал: %s", message)

    async def on_resumed(self) -> None:
        # Связь с Discord восстановилась после короткого обрыва — сразу проверяем голос.
        log.info("Соединение с Discord восстановлено.")
        ok, message = await self.ensure_in_voice()
        if not ok:
            log.warning("После переподключения не удалось зайти в голосовой канал: %s", message)
        elif not message.startswith("уже"):
            log.info("После переподключения: %s", message)

    async def close(self) -> None:
        for task in (
            self._reconnect_task,
            self._watchdog_task,
            self._presence_task,
            self._summary_task,
        ):
            if task is not None and not task.done():
                task.cancel()
        # Сохраняем накопленное время в голосовом канале перед остановкой.
        self._stop_voice_timer()
        await super().close()

    # ------------------------------------------------------------------ #
    # Голос
    # ------------------------------------------------------------------ #

    def target_channel(self) -> Optional[discord.VoiceChannel | discord.StageChannel]:
        guild = self.get_guild(self.target_guild_id)
        if guild is None:
            return None
        channel = guild.get_channel(self.target_channel_id)
        if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            return channel
        return None

    def target_name(self) -> str:
        channel = self.target_channel()
        if channel is None:
            return f"канал с ID {self.target_channel_id}"
        return f"«{channel.name}»"

    async def ensure_in_voice(self) -> tuple[bool, str]:
        """Проверить, что бот сидит в целевом канале, и при необходимости зайти/перейти."""
        try:
            ok, message = await self._ensure_in_voice()
        except BaseException:
            await self.update_presence(force=True)
            raise

        now = discord.utils.utcnow()
        if ok:
            if self._connect_failed_since is not None:
                failed_for = (now - self._connect_failed_since).total_seconds()
                was_notified = self._connect_failure_notified
                self._connect_failed_since = None
                self._connect_failure_notified = False
                self._last_connect_error = None
                if was_notified:
                    log.info(
                        "Снова получилось подключиться к голосовому каналу %s (не получалось %s).",
                        self.target_name(),
                        format_short_duration(failed_for),
                    )
                    await self._notify_owner(
                        f"✅ Снова получилось подключиться к голосовому каналу {self.target_name()}."
                    )
        else:
            if self._connect_failed_since is None:
                self._connect_failed_since = now
            self._last_connect_error = message

        # После любой попытки обновляем статус («сижу в войсе ...» / «не в войсе»).
        await self.update_presence(force=True)
        return ok, message

    async def _ensure_in_voice(self) -> tuple[bool, str]:
        async with self._voice_lock:
            channel = self.target_channel()
            if channel is None:
                self._stop_voice_timer()
                return False, "целевой голосовой канал не найден (проверьте VOICE_CHANNEL_ID)"
            guild = channel.guild

            # Бот должен сидеть только в одном канале: если он завис в другом сервере — выходим.
            for other_guild in self.guilds:
                if other_guild.id == guild.id:
                    continue
                other_vc = other_guild.voice_client
                if isinstance(other_vc, discord.VoiceClient):
                    await safe_disconnect(other_vc)

            vc = guild.voice_client

            if isinstance(vc, discord.VoiceClient) and vc.is_connected():
                if vc.channel is not None and vc.channel.id == channel.id:
                    self._start_voice_timer()
                    self._sync_participants(channel=channel)
                    return True, f"уже в «{channel.name}»"

                # Бот в другом канале этого же сервера — пробуем переместиться.
                try:
                    await vc.move_to(channel, timeout=VOICE_TIMEOUT)
                except Exception as exc:  # noqa: BLE001
                    log.warning("move_to в «%s» не сработал: %s", channel.name, exc)
                else:
                    if vc.is_connected() and vc.channel is not None and vc.channel.id == channel.id:
                        self._stop_voice_timer()
                        self._start_voice_timer()
                        self._sync_participants(channel=channel)
                        return True, f"переместился в «{channel.name}»"
                await safe_disconnect(vc)
            elif isinstance(vc, discord.VoiceClient):
                # Остался «мёртвый» клиент от прошлого подключения.
                await safe_disconnect(vc)

            self._stop_voice_timer()  # пока не подключились — не «сидим»
            try:
                await channel.connect(
                    timeout=VOICE_TIMEOUT,
                    reconnect=True,
                    self_deaf=True,  # бот не слушает голосовой чат
                    self_mute=True,  # и сам ничего не передаёт
                )
            except asyncio.TimeoutError:
                return False, "таймаут подключения к голосовому каналу"
            except discord.Forbidden:
                return (
                    False,
                    "нет прав на подключение (нужны права «Просматривать канал» и «Подключаться»)",
                )
            except discord.ClientException as exc:
                return False, f"Discord отклонил подключение: {exc}"
            except Exception as exc:  # noqa: BLE001
                return False, f"ошибка подключения: {exc}"

            self._start_voice_timer()
            self._sync_participants(channel=channel)
            log.info("Подключился к голосовому каналу «%s» (сервер «%s»)", channel.name, guild.name)
            return True, f"подключился к «{channel.name}»"

    # ------------------------------------------------------------------ #
    # Учёт времени в голосовом канале
    # ------------------------------------------------------------------ #

    def _start_voice_timer(self) -> None:
        if self._voice_since is None:
            now = discord.utils.utcnow()
            self._voice_since = now
            self._stats_last = now

    def _flush_voice_time(self) -> None:
        """Добавить в статистику время, прошедшее с прошлой отметки (бот и участники)."""
        now = discord.utils.utcnow()
        changed = False
        if self._voice_since is not None and self._stats_last is not None:
            delta = (now - self._stats_last).total_seconds()
            if delta > 0:
                self.stats.add(_today_key(), delta)
                self._stats_last = now
                changed = True
        if self._flush_participants(now):
            changed = True
        if changed:
            self.stats.save()

    def _stop_voice_timer(self) -> None:
        self._flush_voice_time()
        self._participant_sessions.clear()
        self._voice_since = None
        self._stats_last = None

    def unaccounted_voice_seconds(self) -> float:
        """Сколько секунд уже насидели, но ещё не записали в статистику."""
        if self._voice_since is None or self._stats_last is None:
            return 0.0
        return max(0.0, (discord.utils.utcnow() - self._stats_last).total_seconds())

    # ---- Учёт участников, которые сидят в канале вместе с ботом ----------

    def _is_target_channel(self, channel: object) -> bool:
        return channel is not None and getattr(channel, "id", None) == self.target_channel_id

    def _tracked_channel(self) -> Optional[discord.VoiceChannel | discord.StageChannel]:
        """Целевой канал, если бот прямо сейчас сидит в нём; иначе None."""
        if self._voice_since is None:
            return None
        channel = self.current_voice_channel()
        if channel is None or channel.id != self.target_channel_id:
            return None
        return channel

    def _sync_participants(
        self, channel: Optional[discord.VoiceChannel | discord.StageChannel] = None
    ) -> None:
        """Сверить, кто сидит в целевом канале вместе с ботом, и обновить учёт.

        channel передаётся, когда бот только что зашёл/переехал и voice_client мог
        ещё не обновиться; иначе канал берётся из текущего голосового подключения.
        """
        now = discord.utils.utcnow()
        if channel is None:
            channel = self._tracked_channel()
        active: dict[int, str] = {}
        if channel is not None:
            for member in getattr(channel, "members", None) or ():
                if getattr(member, "bot", False):
                    continue  # другие боты участниками не считаются
                if self.user is not None and member.id == self.user.id:
                    continue
                name = (
                    getattr(member, "display_name", None)
                    or getattr(member, "name", None)
                    or f"Пользователь {member.id}"
                )
                active[int(member.id)] = str(name)

        changed = False
        day_key = _today_key()
        # 1) Кто ушёл из канала — записываем накопленное время и перестаём следить.
        for uid in list(self._participant_sessions):
            session = self._participant_sessions[uid]
            if uid not in active:
                delta = (now - session.last).total_seconds()
                if delta > 0:
                    self.stats.add_participant(uid, day_key, delta, session.name)
                    changed = True
                del self._participant_sessions[uid]
            elif active[uid] != session.name:
                session.name = active[uid]
                entry = self.stats.participants.get(str(uid))
                if entry is not None:
                    entry["name"] = session.name
                    changed = True
        # 2) Кто появился — начинаем следить с этого момента.
        for uid, name in active.items():
            if uid not in self._participant_sessions:
                self._participant_sessions[uid] = _ParticipantSession(name=name, last=now)
                changed = True
        if changed:
            self.stats.save()

    def _flush_participants(self, now: Optional[datetime] = None) -> bool:
        """Записать в stats накопленное время участников (без сохранения на диск)."""
        if not self._participant_sessions:
            return False
        now = now or discord.utils.utcnow()
        day_key = _today_key()
        changed = False
        for uid, session in self._participant_sessions.items():
            delta = (now - session.last).total_seconds()
            if delta > 0:
                self.stats.add_participant(uid, day_key, delta, session.name)
                session.last = now
                changed = True
        return changed

    # ---- Недельный топ участников -----------------------------------------

    def weekly_top(
        self,
        now_local: Optional[datetime] = None,
        *,
        limit: Optional[int] = TOP_LIMIT,
    ) -> list[tuple[int, str, float]]:
        """Топ участников за текущую неделю (с понедельника): [(id, имя, секунды)]."""
        now_local = now_local or datetime.now()
        monday, _ = week_bounds(now_local)
        keys = {
            (monday + timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(7)
        }
        totals: dict[str, float] = {}
        names: dict[str, str] = {}
        for uid, entry in self.stats.participants.items():
            seconds = sum(v for k, v in entry.get("days", {}).items() if k in keys)
            if seconds > 0:
                totals[uid] = totals.get(uid, 0.0) + seconds
                names[uid] = entry.get("name") or f"Пользователь {uid}"
        # Добавляем «живое» время тех, кто сидит в канале прямо сейчас.
        now_utc = discord.utils.utcnow()
        for uid, session in self._participant_sessions.items():
            delta = max(0.0, (now_utc - session.last).total_seconds())
            key = str(uid)
            if delta > 0:
                totals[key] = totals.get(key, 0.0) + delta
            if key in totals:
                names[key] = session.name
        entries: list[tuple[int, str, float]] = []
        for key, seconds in totals.items():
            if seconds <= 0 or not key.isdigit():
                continue
            entries.append((int(key), names.get(key, f"Пользователь {key}"), seconds))
        entries.sort(key=lambda item: (-item[2], item[1].casefold()))
        return entries[:limit] if limit is not None else entries

    def top_embed(self, now_local: Optional[datetime] = None, *, limit: int = TOP_LIMIT) -> discord.Embed:
        """Embed для команды /top: топ участников за текущую неделю с ачивками."""
        now_local = now_local or datetime.now()
        entries = self.weekly_top(now_local, limit=limit)
        monday, _ = week_bounds(now_local)
        sunday = monday + timedelta(days=6)
        period_start = monday.strftime("%d.%m")
        period_end = sunday.strftime("%d.%m.%Y")
        countdown = format_top_countdown(now_local)
        embed = discord.Embed(
            title="🏆 Топ участников войса за неделю",
            colour=discord.Colour.from_rgb(88, 101, 242),
        )
        lines = [
            f"Период: **{period_start} – {period_end}**",
            f"⏳ До обновления топа осталось: **{countdown}**",
            "",
        ]
        if entries:
            for rank, (_uid, name, seconds) in enumerate(entries):
                medal = TOP_MEDALS[rank] if rank < len(TOP_MEDALS) else f"{rank + 1}."
                shown = name if len(name) <= 28 else name[:27].rstrip() + "…"
                line = f"{medal} **{discord.utils.escape_markdown(shown)}** — {format_duration(seconds)}"
                tags = top_achievements(rank, seconds)
                if tags:
                    line += " · " + " · ".join(tags)
                lines.append(line)
        else:
            lines.append("Пока никто не сидел в войсе вместе с ботом за эту неделю.")
        embed.description = "\n".join(lines)
        embed.set_footer(
            text="Считается время в целевом канале вместе с ботом · неделя пн–вс, сброс в понедельник 00:00"
        )
        return embed

    # ---- Карточка для /stats ----------------------------------------------

    def build_stats_card(self) -> Optional[bytes]:
        """PNG-карточка статистики или None, если Pillow недоступен / не получилось нарисовать."""
        if Image is None:
            return None
        try:
            now_local = datetime.now()
            extra = self.unaccounted_voice_seconds()
            session: Optional[float] = None
            if self._voice_since is not None:
                session = (discord.utils.utcnow() - self._voice_since).total_seconds()
            return render_stats_card_png(self.stats, now_local, session, extra, theme=self.card_theme)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось нарисовать карточку статистики: %s", exc)
            return None

    # ------------------------------------------------------------------ #
    # Уведомления в ЛС
    # ------------------------------------------------------------------ #

    async def _notify_owner(self, text: str) -> bool:
        """Отправить сообщение в ЛС OWNER_ID. Возвращает True, если оно ушло."""
        if self.owner_id is None:
            return False
        try:
            user = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
            await user.send(text[:1900])
            return True
        except discord.Forbidden:
            log.warning(
                "Не удалось отправить уведомление в ЛС %s: личные сообщения закрыты.",
                self.owner_id,
            )
            return False
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось отправить уведомление в ЛС: %s", exc)
            return False

    async def _check_connect_failure_notice(self) -> None:
        """Если не получается зайти в канал уже 5 минут — один раз пишем в ЛС."""
        if (
            not self.auto_stay
            or self._connect_failed_since is None
            or self._connect_failure_notified
        ):
            return
        elapsed = (discord.utils.utcnow() - self._connect_failed_since).total_seconds()
        if elapsed < CONNECT_FAILURE_NOTIFY_AFTER:
            return
        self._connect_failure_notified = True
        reason = self._last_connect_error or "причина неизвестна"
        name = self.target_name()
        log.warning(
            "Не удаётся подключиться к голосовому каналу %s уже %s: %s",
            name,
            format_short_duration(elapsed),
            reason,
        )
        await self._notify_owner(
            f"⚠️ Не могу зайти в голосовой канал {name} уже {format_short_duration(elapsed)}.\n"
            f"Причина: {reason}.\nБуду продолжать пробовать."
        )

    # ------------------------------------------------------------------ #
    # Статус бота
    # ------------------------------------------------------------------ #

    def current_voice_channel(self) -> Optional[discord.VoiceChannel | discord.StageChannel]:
        """Канал, в котором бот реально сидит прямо сейчас (или None)."""
        guild = self.get_guild(self.target_guild_id)
        if guild is None:
            return None
        vc = guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel is not None:
            return vc.channel
        return None

    def presence_text(self) -> str:
        channel = self.current_voice_channel()
        if channel is None:
            return PRESENCE_NOT_IN_VOICE
        base = f"сижу в войсе «{channel.name}»"
        if self._voice_since is None:
            return base[:PRESENCE_MAX_LEN]
        elapsed = (discord.utils.utcnow() - self._voice_since).total_seconds()
        if elapsed < 60:
            return base[:PRESENCE_MAX_LEN]
        suffix = f" уже {format_short_duration(elapsed)}"
        room = max(1, PRESENCE_MAX_LEN - len(suffix))
        return base[:room] + suffix

    def latency_ms(self) -> Optional[float]:
        return None if math.isnan(self.latency) else self.latency * 1000

    async def update_presence(self, *, force: bool = False) -> None:
        """Показать в статусе бота, сидит ли он в войсе и в каком канале."""
        text = self.presence_text()
        if not force and text == self._presence_text:
            return
        try:
            await self.change_presence(
                activity=discord.CustomActivity(name=text),
                status=discord.Status.online,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("Не удалось обновить статус бота: %s", exc)
            return
        self._presence_text = text
        log.debug("Статус бота: %s", text)

    async def _presence_loop(self) -> None:
        """Раз в минуту сохраняет статистику и обновляет статус со временем в войсе."""
        try:
            while not self.is_closed():
                await asyncio.sleep(PRESENCE_REFRESH_INTERVAL)
                self._sync_participants()
                self._flush_voice_time()
                await self._check_connect_failure_notice()
                await self.update_presence()
        except asyncio.CancelledError:
            return

    # ------------------------------------------------------------------ #
    # Ежедневные итоги в ЛС
    # ------------------------------------------------------------------ #

    def summary_text(self, day_key: str, now_local: datetime) -> str:
        """Текст ежедневных итогов дня для ЛС."""
        extra = self.unaccounted_voice_seconds()
        total_today = self.stats.today(day_key) + extra
        total_all = self.stats.total_seconds + extra
        lines = [
            f"📊 Итоги дня за {now_local.strftime('%d.%m.%Y')}:",
            f"Сегодня в войсе: {format_duration(total_today)}",
        ]
        if self._voice_since is not None:
            session = (discord.utils.utcnow() - self._voice_since).total_seconds()
            lines.append(f"Сейчас: в войсе (сессия идёт {format_duration(session)})")
        else:
            lines.append("Сейчас: не в войсе")
        lines.append(f"За всё время: {format_duration(total_all)}")
        return "\n".join(lines)

    async def _send_daily_summary(self, day_key: str, now_local: datetime) -> bool:
        """Отправить итоги дня в ЛС (один раз за день). True — отправлено или уже отправлено."""
        if self.owner_id is None:
            return False
        if self.stats.last_summary_date == day_key:
            return True
        self._flush_voice_time()
        text = self.summary_text(day_key, now_local)
        sent = await self._notify_owner(text)
        if sent:
            self.stats.last_summary_date = day_key
            self.stats.save()
            log.info("Итоги дня за %s отправлены в ЛС.", now_local.strftime("%d.%m.%Y"))
        else:
            log.warning("Не удалось отправить итоги дня за %s в ЛС.", now_local.strftime("%d.%m.%Y"))
        return sent

    async def _daily_summary_loop(self) -> None:
        """Раз в день в DAILY_SUMMARY_TIME (локальное время ПК) присылает итоги дня в ЛС."""
        if self.owner_id is None or self.daily_summary_time is None:
            return
        hour, minute = self.daily_summary_time
        try:
            while not self.is_closed():
                now_local = datetime.now()
                target = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if now_local >= target:
                    day_key = now_local.strftime("%Y-%m-%d")
                    await self._send_daily_summary(day_key, now_local)
                    target = target + timedelta(days=1)
                delay = (target - datetime.now()).total_seconds()
                # Проверяемся раз в минуту — так смена времени на ПК не собьёт расписание.
                await asyncio.sleep(max(1.0, min(delay, 60.0)))
        except asyncio.CancelledError:
            return

    def _schedule_reconnect(self, delay: float) -> None:
        if not self.auto_stay:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(
            self._reconnect_after(delay), name="voice-reconnect"
        )

    async def _reconnect_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        if self.is_closed() or not self.auto_stay:
            return
        ok, message = await self.ensure_in_voice()
        if ok:
            if not message.startswith("уже"):
                log.info("Возврат в канал: %s", message)
            if self._pending_return_notice:
                self._pending_return_notice = False
                await self._notify_owner(f"✅ Вернулся в голосовой канал {self.target_name()}.")
        else:
            log.warning("Не удалось вернуться в голосовой канал: %s", message)

    async def _watchdog(self) -> None:
        """Раз в 10 секунд проверяет, что бот действительно сидит в целевом канале."""
        last_problem: Optional[str] = None
        try:
            while not self.is_closed():
                await asyncio.sleep(WATCHDOG_INTERVAL)

                if not self.auto_stay:
                    last_problem = None
                    continue

                channel = self.target_channel()
                if channel is None:
                    problem = "целевой канал не найден"
                    if problem != last_problem:
                        log.warning(
                            "Сторож: целевой канал %s не найден. Проверьте VOICE_CHANNEL_ID в .env.",
                            self.target_channel_id,
                        )
                        last_problem = problem
                    continue

                vc = channel.guild.voice_client
                if (
                    isinstance(vc, discord.VoiceClient)
                    and vc.is_connected()
                    and vc.channel is not None
                    and vc.channel.id == channel.id
                ):
                    last_problem = None
                    continue

                ok, message = await self.ensure_in_voice()
                if ok:
                    if not message.startswith("уже"):
                        log.info("Сторож вернул бота в канал: %s", message)
                    last_problem = None
                elif message != last_problem:
                    log.warning("Сторож: подключиться не удалось: %s", message)
                    last_problem = message
        except asyncio.CancelledError:
            return

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.user is None or member.guild.id != self.target_guild_id:
            return

        if member.id != self.user.id:
            # Участник зашёл/вышел/переместился: обновляем учёт, если это касается
            # целевого канала или кого-то из тех, за кем мы уже следим.
            touches_target = self._is_target_channel(before.channel) or self._is_target_channel(after.channel)
            if touches_target or member.id in self._participant_sessions:
                self._sync_participants()
            return

        # Всё хорошо: бот в целевом канале (зашёл сам или мы его только что вернули).
        if after.channel is not None and after.channel.id == self.target_channel_id:
            self._start_voice_timer()
            self._sync_participants(channel=after.channel)
            if self._pending_return_notice:
                self._pending_return_notice = False
                await self._notify_owner(
                    f"✅ Вернулся в голосовой канал «{after.channel.name}» (сервер «{member.guild.name}»)."
                )
            await self.update_presence()
            return

        # Бота кикнули, отключили или перетащили в другой канал — таймер сбрасываем.
        self._stop_voice_timer()
        await self.update_presence()

        guild_name = member.guild.name
        if after.channel is None:
            left_name = before.channel.name if before.channel is not None else self.target_name()
            what = f"выкинули из голосового канала «{left_name}»"
        else:
            what = f"переместили в канал «{after.channel.name}»"

        if not self.auto_stay:
            log.info("Бота %s.", what)
            await self._notify_owner(
                f"⚠️ Меня {what} (сервер «{guild_name}»). Автовозврат выключен."
            )
            return

        # after.channel is None — бота кикнули/отключили; иначе — перетащили в другой канал.
        delay = RECONNECT_DELAY if after.channel is None else MOVE_BACK_DELAY
        log.info("Бота %s — возвращаюсь в целевой канал.", what)
        self._pending_return_notice = True
        await self._notify_owner(
            f"🔄 Меня {what} (сервер «{guild_name}»). Возвращаюсь в {self.target_name()}."
        )
        self._schedule_reconnect(delay)


class VoiceCog(commands.Cog):
    """Слэш-команды для управления ботом."""

    def __init__(self, bot: VoiceSitter) -> None:
        self.bot = bot

    # -------------------------------------------------------------- #

    @app_commands.command(
        name="status",
        description="Показать, где сидит бот, сколько времени, пинг и аптайм",
    )
    @app_commands.guild_only()
    async def status(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
            return

        bot = self.bot
        vc = guild.voice_client
        in_voice = isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel is not None
        now = discord.utils.utcnow()

        if in_voice:
            current = f"в канале {vc.channel.mention}"  # type: ignore[union-attr]
            if bot._voice_since is not None:
                sitting = format_duration((now - bot._voice_since).total_seconds())
            else:
                sitting = "—"
        else:
            current = "не в голосовом канале на этом сервере"
            sitting = "—"

        target = bot.target_channel()
        if target is None:
            target_text = f"не найден (ID {bot.target_channel_id}) — проверьте VOICE_CHANNEL_ID в .env"
        else:
            target_text = f"{target.mention} (сервер «{target.guild.name}»)"

        latency = bot.latency_ms()
        embed = discord.Embed(
            title="Голосовой бот",
            colour=discord.Colour.from_rgb(88, 101, 242) if in_voice else discord.Colour.dark_grey(),
        )
        embed.add_field(name="Сейчас", value=current, inline=False)
        embed.add_field(name="Целевой канал", value=target_text, inline=False)
        embed.add_field(name="Сидит в канале", value=sitting, inline=True)
        embed.add_field(
            name="Аптайм",
            value=format_duration((now - bot._started_at).total_seconds()),
            inline=True,
        )
        embed.add_field(name="Автовозврат", value="включён" if bot.auto_stay else "выключен", inline=True)
        embed.add_field(
            name="Пинг",
            value=f"{latency:.0f} мс" if latency is not None else "—",
            inline=True,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # -------------------------------------------------------------- #

    @app_commands.command(
        name="stats",
        description="Статистика времени в войсе: сегодня, за всё время и картинка с графиком",
    )
    @app_commands.guild_only()
    async def stats(self, interaction: discord.Interaction) -> None:
        bot = self.bot
        now_local = datetime.now()
        today_key = now_local.strftime("%Y-%m-%d")
        extra = bot.unaccounted_voice_seconds()

        today_total = bot.stats.today(today_key) + extra
        all_total = bot.stats.total_seconds + extra

        embed = discord.Embed(
            title="Статистика в войсе",
            colour=discord.Colour.from_rgb(88, 101, 242),
        )
        embed.add_field(
            name=f"Сегодня ({now_local.strftime('%d.%m')})",
            value=format_duration(today_total),
            inline=False,
        )
        embed.add_field(name="За всё время", value=format_duration(all_total), inline=False)
        if bot._voice_since is not None:
            session = (discord.utils.utcnow() - bot._voice_since).total_seconds()
            embed.add_field(name="Сейчас в войсе", value=format_duration(session), inline=False)
        else:
            embed.add_field(name="Сейчас", value="не в голосовом канале", inline=False)
        embed.set_footer(text="Считается время, когда бот сидит в целевом канале")
        png = bot.build_stats_card()
        if png is None:
            # Pillow не установлен или картинка не нарисовалась — шлём хотя бы текст.
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        file = discord.File(io.BytesIO(png), filename=STATS_CARD_FILENAME)
        embed.set_image(url=f"attachment://{STATS_CARD_FILENAME}")
        await interaction.response.send_message(embed=embed, file=file, ephemeral=True)

    # -------------------------------------------------------------- #

    @app_commands.command(
        name="top",
        description="Топ участников канала за неделю — кто сколько просидел в войсе вместе с ботом",
    )
    @app_commands.guild_only()
    async def top(self, interaction: discord.Interaction) -> None:
        embed = self.bot.top_embed()
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # -------------------------------------------------------------- #

    @app_commands.command(name="ping", description="Проверить, что бот на связи, и показать задержку")
    @app_commands.guild_only()
    async def ping(self, interaction: discord.Interaction) -> None:
        latency = self.bot.latency_ms()
        if latency is None:
            text = "🏓 Понг! Бот на связи."
        else:
            text = f"🏓 Понг! Задержка: {latency:.0f} мс."
        await interaction.response.send_message(text, ephemeral=True)


def setup_logging(log_path: Optional[Path] = None) -> None:
    """Логи в консоль и в файл bot.log (с ротацией, чтобы файл не рос бесконечно)."""
    path = log_path or LOG_PATH
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass

    console = logging.StreamHandler()
    console.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    )
    root.addHandler(console)

    try:
        file_handler = RotatingFileHandler(
            path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError as exc:
        log.warning("Не удалось открыть файл лога %s (%s) — пишу только в консоль.", path, exc)
    else:
        file_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        root.addHandler(file_handler)
        log.info("Лог пишется в файл %s", path)

    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("discord.http").setLevel(logging.WARNING)


def _run_bot_forever(config: Config) -> int:
    """Запускает бота и сам переподключается, если пропал интернет или связь с Discord."""
    async def runner(client: VoiceSitter) -> None:
        async with client:
            # reconnect=False: при обрыве связи выходим из start() и пробуем заново
            # через CONNECTION_RETRY_DELAY, не дожидаясь растущей паузы discord.py.
            await client.start(config.token, reconnect=False)

    while True:
        bot = VoiceSitter(config)
        try:
            asyncio.run(runner(bot))
        except discord.LoginFailure:
            log.error(
                "Discord не принял токен. Перевыпустите токен в Developer Portal "
                "(Bot -> Reset Token) и проверьте DISCORD_TOKEN в .env."
            )
            return 1
        except discord.PrivilegedIntentsRequired:
            log.error(
                "В Developer Portal выключены нужные интенты. Для этого бота нужны только "
                "Guilds и Guild Voice States — они не привилегированные."
            )
            return 1
        except SetupError as exc:
            log.error("%s", exc)
            return 1
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            reason = f"{type(exc).__name__}: {str(exc)[:160]}".rstrip(": ")
            if bot._ready_once:
                log.warning(
                    "Связь с Discord потеряна (%s). Переподключаюсь каждые %.0f с...",
                    reason,
                    CONNECTION_RETRY_DELAY,
                )
            else:
                log.warning(
                    "Не удалось подключиться к Discord (%s). Повтор через %.0f с...",
                    reason,
                    CONNECTION_RETRY_DELAY,
                )
        else:
            log.warning(
                "Соединение с Discord закрыто. Переподключаюсь через %.0f с...",
                CONNECTION_RETRY_DELAY,
            )
        time.sleep(CONNECTION_RETRY_DELAY)


def main() -> int:
    setup_logging()
    try:
        # utf-8-sig — чтобы файл .env читался и с BOM, и без него.
        load_dotenv(BASE_DIR / ".env", encoding="utf-8-sig")
    except UnicodeDecodeError:
        log.error(
            "Файл .env не в кодировке UTF-8. Пересохраните его в UTF-8 "
            "(Блокнот: Сохранить как -> Кодировка: UTF-8)."
        )
        return 2

    try:
        config = Config.from_env()
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    try:
        return _run_bot_forever(config)
    except KeyboardInterrupt:
        log.info("Остановлено.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
