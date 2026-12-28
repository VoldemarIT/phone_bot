"""
Бот: извлекает номера телефонов из текста, .txt файлов и фото (OCR).

Умеет:
  • формат на выбор: только номер / номер — название компании
  • тип номера: все / только мобильные / только городские
  • исключать «кривые» российские номера (+7 (1234)...)
  • OCR фото (визитки, скриншоты) через Tesseract:
      – сначала шлёт весь распознанный текст,
      – потом вытаскивает номера
  • меню: формат / статистика / сброс
  • экспорт CSV
  • статистика личная + общая
"""
import asyncio
import csv
import html as _html
import io
import os
import re

import phonenumbers
from phonenumbers import PhoneNumberType

import pytesseract
from PIL import Image, ImageOps, ImageFilter

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile, BotCommand, MenuButtonCommands, BotCommandScopeDefault,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from dotenv import load_dotenv

from db import (
    init_db, get_user_pref, set_user_pref,
    get_skip_bad_ru, set_skip_bad_ru,
    get_filter_type, set_filter_type,
    increment_user_stats, get_user_stats, get_global_stats,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise SystemExit("Не задан BOT_TOKEN. Установи переменную окружения или .env файл.")

# Путь к Tesseract. Если установлен в другое место — поправь.
# Путь к Tesseract — только для Windows (локально).
# На Linux (Render/Docker) Tesseract ставится через apt и находится в PATH,
# поэтому путь задавать не нужно.
import sys

if sys.platform == "win32":
    TESSERACT_CMD = os.getenv("TESSERACT_CMD", r"Z:\Games\Tesseract-OCR\tesseract.exe")
    if os.path.exists(TESSERACT_CMD):
        pytesseract.pytesseract.tesseract_cmd = TESSERACT_CMD

PHONE_CANDIDATE = re.compile(r'\+?\d[\d \t\-()]{7,}\d')
SEND_DELAY = 0.3
MAX_FILE_SIZE = 10 * 1024 * 1024
MAX_PHONES_PER_MESSAGE = 200
MAX_NAME_LENGTH = 60
MIN_IMAGE_SIDE = 200


# ==== Нормализация ====

def normalize_phone(raw: str, skip_bad_ru: bool = True) -> str | None:
    digits = re.sub(r'\D', '', raw)
    n = len(digits)
    if n == 10:
        return _format_ru('7' + digits)
    if n == 11:
        if digits[0] == '8':
            return _format_ru('7' + digits[1:])
        if digits[0] == '7':
            return _format_ru(digits)
        return f'+{digits[0]} ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}'
    if 12 <= n <= 15:
        if digits[0] == '7' and skip_bad_ru:
            return None
        return '+' + digits
    return None


def _format_ru(d: str) -> str:
    return f'+{d[0]} ({d[1:4]}) {d[4:7]}-{d[7:9]}-{d[9:11]}'


def get_phone_type(normalized: str) -> str:
    try:
        parsed = phonenumbers.parse(normalized, None)
        if not phonenumbers.is_valid_number(parsed):
            return 'unknown'
        t = phonenumbers.number_type(parsed)
        if t == PhoneNumberType.MOBILE:
            return 'mobile'
        if t == PhoneNumberType.FIXED_LINE:
            return 'fixed'
        if t == PhoneNumberType.FIXED_LINE_OR_MOBILE:
            return 'mobile'
        return 'unknown'
    except phonenumbers.NumberParseException:
        return 'unknown'


# ==== OCR ====

def _preprocess_for_ocr(img: Image.Image) -> Image.Image:
    """Готовит изображение для Tesseract: инверсия тёмного фона, увеличение, контраст."""
    from PIL import ImageStat

    img = ImageOps.exif_transpose(img)  # повернуть по EXIF
    if img.mode != 'L':
        img = img.convert('L')

    # Тёмный фон (средняя яркость < 128) → инвертируем,
    # чтобы получить тёмный текст на светлом фоне.
    mean = ImageStat.Stat(img).mean[0]
    if mean < 128:
        img = ImageOps.invert(img)

    w, h = img.size

    # Увеличение: маленькие до 1000 px, средние (скриншоты ~1920) в 2x
    if min(w, h) < 1000:
        scale = 1000 / min(w, h)
    elif max(w, h) < 2400:
        scale = 2.0
    else:
        scale = 1.0

    if scale > 1.0:
        new_w, new_h = int(w * scale), int(h * scale)
        if max(new_w, new_h) > 3800:
            k = 3800 / max(new_w, new_h)
            new_w, new_h = int(new_w * k), int(new_h * k)
        img = img.resize((new_w, new_h), Image.LANCZOS)

    img = ImageOps.autocontrast(img)
    # MedianFilter убран — он размывает мелкий шрифт
    return img


def _fix_ocr_digits(text: str) -> str:
    """Частые OCR-ошибки в цифрах."""
    def fix_word(m: re.Match) -> str:
        w = m.group(0)
        if sum(c.isdigit() for c in w) < 5:
            return w
        return (w
                .replace('O', '0').replace('o', '0')
                .replace('I', '1').replace('l', '1')
                .replace('S', '5').replace('s', '5')
                .replace('B', '8')
                .replace('З', '3').replace('О', '0')
                )
    return re.sub(r'\S+', fix_word, text)


def ocr_image(img_bytes: bytes) -> str:
    """OCR с whitelist цифр — точнее для номеров."""
    img = Image.open(io.BytesIO(img_bytes))
    img = _preprocess_for_ocr(img)
    config = r'--psm 6 -c tessedit_char_whitelist=0123456789+-() '
    text = pytesseract.image_to_string(img, lang='rus+eng', config=config)
    return _fix_ocr_digits(text)


def ocr_image_text(img_bytes: bytes) -> str:
    """OCR без whitelist — распознаёт весь текст (буквы + цифры)."""
    img = Image.open(io.BytesIO(img_bytes))
    img = _preprocess_for_ocr(img)
    config = r'--psm 6'
    text = pytesseract.image_to_string(img, lang='rus+eng', config=config)
    return _fix_ocr_digits(text)

# ==== Парсинг названий ====

def _clean_name(s: str) -> str:
    s = re.sub(r'\[[^\]]*\]', ' ', s)
    s = re.sub(r'[|•●·]', ' ', s)
    s = re.sub(r'[:;,]+', ' ', s)
    s = s.strip()
    s = re.sub(r'^[-—–]+\s*', '', s)
    s = re.sub(r'^\d{1,2}\s+', '', s)
    s = re.sub(r'\s+', ' ', s)
    s = s.strip(' -—–')
    if len(s) > 80:
        return ''
    if '[' in s or ']' in s:
        return ''
    if len(s) > MAX_NAME_LENGTH:
        s = s[:MAX_NAME_LENGTH].rstrip() + '…'
    return s


def extract_phones_with_names(
    text: str,
    skip_bad_ru: bool = True,
    filter_type: str = "all",
) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        matches = list(PHONE_CANDIDATE.finditer(line))
        if not matches:
            continue
        name = _clean_name(line[:matches[0].start()])
        for m in matches:
            norm = normalize_phone(m.group(0), skip_bad_ru=skip_bad_ru)
            if not norm or norm in seen:
                continue
            if filter_type != "all":
                ptype = get_phone_type(norm)
                if ptype != filter_type:
                    continue
            seen.add(norm)
            result.append((norm, name))
    return result


def format_phone(phone: str, name: str, with_name: bool) -> str:
    return f"{phone} — {name}" if (with_name and name) else phone


def make_csv(rows: list[tuple[str, str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['phone', 'name'])
    for phone, name in rows:
        writer.writerow([phone, name])
    return ('\ufeff' + buf.getvalue()).encode('utf-8')


# ==== Бот ====

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


async def set_bot_commands(bot: Bot) -> None:
    commands = [
        BotCommand(command="start", description="🏠 Главное меню"),
        BotCommand(command="format", description="🎛 Формат вывода"),
        BotCommand(command="stats", description="📊 Статистика"),
        BotCommand(command="help", description="❓ Помощь"),
    ]
    await bot.set_my_commands(commands, scope=BotCommandScopeDefault())
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def send_safe(message: Message, text: str):
    try:
        return await message.answer(text)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        return await message.answer(text)


async def send_long_text(message: Message, text: str, header: str = "📄 Распознанный текст"):
    """Отправляет длинный текст частями, экранируя HTML."""
    text = (text or "").strip()
    if not text:
        await message.answer(f"{header}: пусто — текст не распознан.")
        return

    await message.answer(f"{header} ({len(text)} симв.):")

    chunk_size = 3500
    for i in range(0, len(text), chunk_size):
        chunk = text[i:i + chunk_size]
        safe = _html.escape(chunk)
        await message.answer(f"<pre>{safe}</pre>", parse_mode="HTML")


async def _safe_edit(cq: CallbackQuery, text: str, **kwargs):
    try:
        await cq.message.edit_text(text, **kwargs)
    except Exception:
        await cq.message.answer(text, **kwargs)


async def send_phones(message: Message, rows: list[tuple[str, str]], with_name: bool):
    await message.answer(f"🔍 Нашёл {len(rows)} номер(ов). Шлю по одному:")
    for phone, name in rows:
        await send_safe(message, format_phone(phone, name, with_name))
        await asyncio.sleep(SEND_DELAY)

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📥 Скачать CSV", callback_data="csv"),
        InlineKeyboardButton(text="🏠 В меню", callback_data="menu:main"),
    ]])
    await message.answer("Готово. Действия:", reply_markup=kb)


# ==== Меню ====

def _main_menu_kb(with_name: bool) -> InlineKeyboardMarkup:
    fmt_label = "с названием" if with_name else "только номер"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🎛 Формат: {fmt_label}", callback_data="menu:format")],
        [
            InlineKeyboardButton(text="📊 Статистика", callback_data="menu:stats"),
            InlineKeyboardButton(text="🔄 Заново", callback_data="menu:restart"),
        ],
    ])


def _format_kb(with_name: bool, skip_bad_ru: bool, filter_type: str) -> InlineKeyboardMarkup:
    no = ("✅ " if not with_name else "") + "Только номер"
    yes = ("✅ " if with_name else "") + "С названием"

    all_l = ("✅ " if filter_type == "all" else "") + "Все"
    mob_l = ("✅ " if filter_type == "mobile" else "") + "Мобильные"
    fix_l = ("✅ " if filter_type == "fixed" else "") + "Городские"

    skip_l = ("✅ " if skip_bad_ru else "") + "Исключать"
    noskip_l = ("✅ " if not skip_bad_ru else "") + "Не исключать"

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=no, callback_data="fmt:0"),
            InlineKeyboardButton(text=yes, callback_data="fmt:1"),
        ],
        [
            InlineKeyboardButton(text=all_l, callback_data="flt:all"),
            InlineKeyboardButton(text=mob_l, callback_data="flt:mobile"),
            InlineKeyboardButton(text=fix_l, callback_data="flt:fixed"),
        ],
        [
            InlineKeyboardButton(text=skip_l, callback_data="bad:1"),
            InlineKeyboardButton(text=noskip_l, callback_data="bad:0"),
        ],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main")],
    ])


def _back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main"),
    ]])


async def _main_menu_text(user_id: int) -> str:
    with_name = await get_user_pref(user_id)
    skip_bad_ru = await get_skip_bad_ru(user_id)
    filter_type = await get_filter_type(user_id)
    user = await get_user_stats(user_id)

    fmt = "с названием" if with_name else "только номер"
    flt = {"all": "все", "mobile": "только мобильные", "fixed": "только городские"}[filter_type]
    bad = "исключаю" if skip_bad_ru else "не исключаю"

    stats_line = (
        f"📊 Извлечено номеров: <b>{user['phones']}</b>"
        if user['phones'] else "📊 Пока ничего не извлёк"
    )
    return (
        "👋 Привет! Пришли текст с номерами, .txt файл или фото (визитку, скриншот) — "
        "вытащу номера и пришлю каждый отдельным сообщением.\n\n"
        f"🎛 Формат: <b>{fmt}</b>\n"
        f"☎️ Тип: <b>{flt}</b>\n"
        f"🚫 4-значный код: <b>{bad}</b>\n"
        f"{stats_line}\n\n"
        "Выбери действие:"
    )


async def _stats_text(user_id: int) -> str:
    user = await get_user_stats(user_id)
    glob = await get_global_stats()
    return (
        f"📊 <b>Твоя статистика</b>\n"
        f"• Номеров извлечено: <b>{user['phones']}</b>\n"
        f"• Сообщений обработано: <b>{user['messages']}</b>\n\n"
        f"🌍 <b>Всего</b>\n"
        f"• Пользователей: <b>{glob['users']}</b>\n"
        f"• Номеров: <b>{glob['phones']}</b>\n"
        f"• Сообщений: <b>{glob['messages']}</b>"
    )


@dp.message(CommandStart())
async def cmd_start(message: Message):
    text = await _main_menu_text(message.from_user.id)
    with_name = await get_user_pref(message.from_user.id)
    await message.answer(text, parse_mode="HTML",
                         reply_markup=_main_menu_kb(with_name))


@dp.message(Command("menu"))
async def cmd_menu(message: Message):
    await cmd_start(message)


@dp.callback_query(F.data == "menu:main")
async def cb_menu_main(cq: CallbackQuery):
    text = await _main_menu_text(cq.from_user.id)
    with_name = await get_user_pref(cq.from_user.id)
    await _safe_edit(cq, text, parse_mode="HTML",
                     reply_markup=_main_menu_kb(with_name))
    await cq.answer()


@dp.callback_query(F.data == "menu:format")
async def cb_menu_format(cq: CallbackQuery):
    with_name = await get_user_pref(cq.from_user.id)
    skip_bad_ru = await get_skip_bad_ru(cq.from_user.id)
    filter_type = await get_filter_type(cq.from_user.id)
    await _safe_edit(
        cq,
        "🎛 <b>Настройки вывода</b>\n\n"
        "Выбери формат, тип номера и исключение «кривых» номеров:",
        parse_mode="HTML",
        reply_markup=_format_kb(with_name, skip_bad_ru, filter_type),
    )
    await cq.answer()


@dp.callback_query(F.data.startswith("fmt:"))
async def cb_format(cq: CallbackQuery):
    with_name = cq.data == "fmt:1"
    await set_user_pref(cq.from_user.id, with_name)
    skip_bad_ru = await get_skip_bad_ru(cq.from_user.id)
    filter_type = await get_filter_type(cq.from_user.id)
    await cq.message.edit_reply_markup(
        reply_markup=_format_kb(with_name, skip_bad_ru, filter_type)
    )
    await cq.answer("Формат: с названием" if with_name else "Формат: только номер")


@dp.callback_query(F.data.startswith("flt:"))
async def cb_filter(cq: CallbackQuery):
    ft = cq.data.split(":", 1)[1]
    if ft not in ("all", "mobile", "fixed"):
        await cq.answer()
        return
    await set_filter_type(cq.from_user.id, ft)
    with_name = await get_user_pref(cq.from_user.id)
    skip_bad_ru = await get_skip_bad_ru(cq.from_user.id)
    await cq.message.edit_reply_markup(
        reply_markup=_format_kb(with_name, skip_bad_ru, ft)
    )
    labels = {"all": "все номера", "mobile": "только мобильные", "fixed": "только городские"}
    await cq.answer(f"Тип: {labels[ft]}")


@dp.callback_query(F.data.startswith("bad:"))
async def cb_bad(cq: CallbackQuery):
    skip = cq.data == "bad:1"
    await set_skip_bad_ru(cq.from_user.id, skip)
    with_name = await get_user_pref(cq.from_user.id)
    filter_type = await get_filter_type(cq.from_user.id)
    await cq.message.edit_reply_markup(
        reply_markup=_format_kb(with_name, skip, filter_type)
    )
    await cq.answer("Исключаю «кривые»" if skip else "Не исключаю «кривые»")


@dp.callback_query(F.data == "menu:stats")
async def cb_menu_stats(cq: CallbackQuery):
    text = await _stats_text(cq.from_user.id)
    await _safe_edit(cq, text, parse_mode="HTML", reply_markup=_back_kb())
    await cq.answer()


@dp.callback_query(F.data == "menu:restart")
async def cb_menu_restart(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    text = await _main_menu_text(cq.from_user.id)
    with_name = await get_user_pref(cq.from_user.id)
    await _safe_edit(cq, text, parse_mode="HTML",
                     reply_markup=_main_menu_kb(with_name))
    await cq.answer("Начинаем заново")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    text = await _stats_text(message.from_user.id)
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("format"))
async def cmd_format(message: Message):
    with_name = await get_user_pref(message.from_user.id)
    skip_bad_ru = await get_skip_bad_ru(message.from_user.id)
    filter_type = await get_filter_type(message.from_user.id)
    await message.answer(
        "🎛 <b>Настройки вывода</b>\n\n"
        "Выбери формат, тип номера и исключение «кривых» номеров:",
        parse_mode="HTML",
        reply_markup=_format_kb(with_name, skip_bad_ru, filter_type),
    )


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "📖 <b>Что я умею</b>\n\n"
        "• Пришли текст с номерами, .txt файл или <b>фото</b> (визитку, скриншот) — "
        "вытащу все номера и пришлю каждый отдельным сообщением.\n"
        "• На фото сначала пришлю <b>весь распознанный текст</b>, потом номера.\n"
        "• Формат на выходе: <code>+7 (XXX) XXX-XX-XX</code>.\n"
        "• Могу добавлять название компании: <code>+7 (XXX) XXX-XX-XX — Название</code>.\n"
        "• Могу фильтровать по типу: <b>только мобильные</b> или <b>только городские</b>.\n"
        "• Можно исключать «кривые» российские номера с 4-значным кодом (+7 (1234)...).\n"
        "• Экспорт всех номеров в CSV (кнопка после выдачи).\n"
        "• Дедупликация: одинаковые номера схлопываются.\n"
        "• Понимаю .txt в UTF-8 и Windows-1251.\n\n"
        "⚠️ <b>OCR</b>: распознавание фото работает лучше на чётких, "
        "хорошо освещённых снимках. На размытых и рукописных — может ошибаться.\n\n"
        "<b>Команды:</b>\n"
        "/start — главное меню\n"
        "/format — формат вывода и фильтры\n"
        "/stats — статистика\n"
        "/help — эта справка",
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "csv")
async def cb_csv(cq: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    rows = data.get("last_rows")
    if not rows:
        await cq.answer("Сначала пришли текст — потом сделаю CSV", show_alert=True)
        return
    file = BufferedInputFile(make_csv(rows), filename="phones.csv")
    await cq.message.answer_document(file, caption=f"CSV · {len(rows)} строк")
    await cq.answer()


# ==== Обработка ====

async def process_text(message: Message, text: str, state: FSMContext):
    with_name = await get_user_pref(message.from_user.id)
    skip_bad_ru = await get_skip_bad_ru(message.from_user.id)
    filter_type = await get_filter_type(message.from_user.id)
    rows = extract_phones_with_names(text, skip_bad_ru=skip_bad_ru, filter_type=filter_type)
    if not rows:
        await message.answer("Номеров не нашёл.")
        return
    if len(rows) > MAX_PHONES_PER_MESSAGE:
        await message.answer(
            f"Нашёл {len(rows)} — это больше лимита ({MAX_PHONES_PER_MESSAGE}). "
            "Пришли частями."
        )
        return

    await increment_user_stats(message.from_user.id, len(rows))
    await state.update_data(last_rows=rows)
    await send_phones(message, rows, with_name)


async def _process_image_bytes(message: Message, img_bytes: bytes, state: FSMContext):
    """OCR: сначала шлём весь текст, потом обрабатываем номера."""
    try:
        img = Image.open(io.BytesIO(img_bytes))
        w, h = img.size
    except Exception:
        await message.answer("Не смог открыть изображение.")
        return

    if min(w, h) < MIN_IMAGE_SIDE:
        await message.answer(
            f"Фото слишком маленькое ({w}×{h}). Пришли картинку побольше — "
            "хотя бы 200×200 px."
        )
        return

    await message.answer("🖼 Распознаю текст на фото…")

    # 1) Полный текст — без whitelist (буквы + цифры)
    try:
        text_full = await asyncio.to_thread(ocr_image_text, img_bytes)
    except Exception as e:
        await message.answer(f"Ошибка OCR: {e}")
        return

    await send_long_text(message, text_full, header="📄 Распознанный текст")

    # 2) Номера — с whitelist цифр (точнее для телефонов)
    try:
        text_digits = await asyncio.to_thread(ocr_image, img_bytes)
    except Exception:
        text_digits = ""

    # Фолбэк: если цифровой проход пустой — ищем номера в полном тексте
    if not text_digits.strip():
        text_digits = text_full

    if not text_digits.strip():
        await message.answer("Номеров на фото не нашёл.")
        return

    await process_text(message, text_digits, state)


@dp.message(F.photo)
async def handle_photo(message: Message, state: FSMContext):
    photo = message.photo[-1]
    if photo.file_size and photo.file_size > MAX_FILE_SIZE:
        await message.answer("Фото слишком большое — не осилю.")
        return

    file_bytes = await bot.download(photo.file_id)
    if file_bytes is None:
        await message.answer("Не смог скачать фото.")
        return
    await _process_image_bytes(message, file_bytes.read(), state)


@dp.message(F.text | F.caption)
async def handle_text(message: Message, state: FSMContext):
    if message.text and message.text.startswith('/'):
        return
    await process_text(message, message.text or message.caption or "", state)


@dp.message(F.document)
async def handle_document(message: Message, state: FSMContext):
    doc = message.document
    if not doc:
        return
    if doc.file_size and doc.file_size > MAX_FILE_SIZE:
        await message.answer("Файл больше 10 МБ — не осилю. Разбей на части.")
        return

    file_bytes = await bot.download(doc.file_id)
    if file_bytes is None:
        await message.answer("Не смог скачать файл.")
        return

    data = file_bytes.read()
    mime = (doc.mime_type or "").lower()
    filename = (doc.file_name or "").lower()

    is_image = (
        mime.startswith("image/")
        or filename.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff"))
    )
    if is_image:
        await _process_image_bytes(message, data, state)
        return

    text: str | None = None
    for enc in ('utf-8', 'cp1251'):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        await message.answer("Кодировка файла не utf-8 и не cp1251.")
        return

    await process_text(message, text, state)


async def main():
    await init_db()
    await set_bot_commands(bot)
    print("Bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())