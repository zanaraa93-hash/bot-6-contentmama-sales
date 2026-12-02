"""
ContentMama Sales — автономный ИИ-менеджер по продажам.

Воронка: Приветствие → Ниша → Презентация PRO → Призыв к действию.
Возражения: дорого / подумаю / не понравится / у конкурентов дешевле.
Горячий лид: хочу / куда платить / оставляю номер → файл + уведомление менеджеру.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove
from dotenv import load_dotenv
from openai import AsyncOpenAI

_PROJECT_DIR = Path(__file__).resolve().parent
load_dotenv(_PROJECT_DIR / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MANAGER_ID = os.getenv("MANAGER_ID", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()

PRICE = "49 000 тг/мес"
PRODUCT = "ContentMama PRO"
TRIAL = "пробная неделя бесплатно"
LEADS_FILE = _PROJECT_DIR / "leads.txt"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("contentmama-sales")


class SalesFunnel(StatesGroup):
    """Шаги воронки продаж."""

    waiting_niche = State()
    after_pitch = State()
    waiting_phone = State()


# ---------- Детекторы ----------
# «не хочу» не считаем горячим лидом (negative lookbehind)
HOT_LEAD_PATTERNS = [
    r"(?<!\bне\s)\bхочу\b",
    r"(?<!\bне\s)хочу\s+попробовать",
    r"(?<!\bне\s)хочу\s+взять",
    r"куда\s+платить",
    r"как\s+оплатить",
    r"оставляю\s+номер",
    r"мой\s+номер",
    r"запишите\s+меня",
    r"беру\s+пробн",
    r"дайте\s+пробн",
    r"готов[аы]?\s+(оплатить|попробовать|начать)",
]

OBJECTION_MAP: list[tuple[str, str, str]] = [
    # (код, regex, ответ) — скидку ловим раньше «дорого»
    (
        "discount",
        r"скидк|сделай(?:те)?\s+дешевле|снизь(?:те)?\s+цен|скинь(?:те)?\s+цен|"
        r"уступк|%\s*скид|скид\s*%|за\s+\d+\s*%",
        (
            f"Понимаю желание сэкономить 💚 Но цену {PRICE} не снижаем — "
            "так мы держим качество контента.\n\n"
            f"Зато можно начать с {TRIAL}: без оплаты, без риска, "
            "смотрите формат на себе.\n\n"
            "Оставите номер — открою пробную неделю?"
        ),
    ),
    (
        "expensive",
        r"дорого|дороговато|не\s+по\s+карману|слишком\s+дорого|цена\s+кусается",
        (
            "Понимаю 💚 49 000 тг/мес звучит серьёзно.\n\n"
            "Но это не «ещё один сервис», а готовый контент на неделю "
            "за ~10 минут — вместо часов ступора «что выложить».\n\n"
            "В неделю это около 12 000 тг. Один клиент с поста часто "
            "окупает подписку.\n\n"
            f"Можем начать с {TRIAL} — без оплаты. "
            "Оставите номер?"
        ),
    ),
    (
        "think",
        r"я\s+подумаю|надо\s+подумать|дайте\s+подумать|позже\s+решу|не\s+сейчас",
        (
            "Конечно, решение лучше спокойное 🙂\n\n"
            "Пока думаете — коротко, что теряете каждый день без плана: "
            "пустой Instagram, выгорание и упущенных клиентов.\n\n"
            f"{TRIAL.capitalize()} как раз для проверки без риска. "
            "Хотите, закреплю вам слот по номеру телефона?"
        ),
    ),
    (
        "dislike",
        r"а\s+если\s+не\s+понравится|если\s+не\s+зайд[её]т|вдруг\s+не\s+подойд[её]т|"
        r"не\s+понравится|гарантия",
        (
            "Отличный вопрос 🙂\n\n"
            f"Именно поэтому есть {TRIAL}: смотрите формат, тексты, "
            "Reels и сторис — и только потом решаете про подписку "
            f"{PRICE}.\n\n"
            "Ничего не списываем заранее. Оставите номер, открою доступ?"
        ),
    ),
    (
        "competitors",
        r"у\s+конкурентов\s+дешевле|есть\s+дешевле|другие\s+дешевле|"
        r"нашёл[аи]?\s+дешевле|конкурент(?:ы|ов|ам|ами|ах)?\s+дешевле|"
        r"дешевле\s+чем\s+у\s+конкурент",
        (
            "Сравнивать полезно 👍\n\n"
            "Часто «дешевле» = шаблоны без вашей ниши или разовые посты. "
            f"{PRODUCT} заточен под бьюти, психологов и коучей: "
            "неделя контента с хуками и призывами под вашу тему.\n\n"
            "Разница не в цене, а во времени и заявках.\n\n"
            f"Проверите сами на {TRIAL} — без оплаты. Напишите номер?"
        ),
    ),
]

PHONE_RE = re.compile(
    r"(?:\+?7|8)?[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}"
)


def normalize_text(text: str) -> str:
    return (text or "").strip().lower()


def detect_objection(text: str) -> tuple[str, str] | None:
    """Возвращает (код, ответ) или None."""
    low = normalize_text(text)
    for code, pattern, reply in OBJECTION_MAP:
        if re.search(pattern, low, flags=re.IGNORECASE):
            return code, reply
    return None


def is_hot_lead(text: str) -> bool:
    low = normalize_text(text)
    return any(re.search(p, low, flags=re.IGNORECASE) for p in HOT_LEAD_PATTERNS)


def extract_phone(text: str) -> str | None:
    if not text:
        return None
    match = PHONE_RE.search(text.replace(" ", ""))
    if match:
        return match.group(0)
    # мягкий вариант: строка с цифрами длиной 10+
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 10:
        return text.strip()
    return None


def contact_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Поделиться контактом", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def pitch_text(niche: str) -> str:
    niche_clean = niche.strip() or "вашей нише"
    return (
        f"Отлично! Для ниши «{niche_clean}» как раз подходит "
        f"<b>{PRODUCT}</b> ✨\n\n"
        f"<b>Что внутри:</b>\n"
        f"• контент на неделю за ~10 минут\n"
        f"• посты, Reels и сторис с хуками и призывами\n"
        f"• под бьюти-мастеров, психологов и коучей\n\n"
        f"<b>Цена:</b> {PRICE}\n\n"
        f"Цель простая: вы пробуете {TRIAL}, убеждаетесь в формате — "
        f"и спокойно решаете про подписку.\n\n"
        f"<b>Готовы взять пробную неделю бесплатно?</b>\n"
        f"Напишите «хочу» или оставьте номер?"
    )


DEFAULT_CLOSING_QUESTION = "Оставите номер — подключу пробную неделю?"

# Если модель всё же «сдаёт» цену — подменяем жёстким шаблоном
_AI_DISCOUNT_LEAK = re.compile(
    r"скидк\w*\s+\d+\s*%|"
    r"\d+\s*%\s*скидк|"
    r"сдела(?:ю|ем)\s+(?:вам\s+)?скидк|"
    r"дам\s+(?:вам\s+)?скидк|"
    r"могу\s+сделать\s+скидк|"
    r"специальн\w*\s+цен|"
    r"сниж(?:у|аем|им)\s+цен",
    re.IGNORECASE,
)

DISCOUNT_SAFE_REPLY = (
    f"Понимаю желание сэкономить 💚 Но цену {PRICE} не снижаем — "
    "так мы держим качество контента.\n\n"
    f"Зато можно начать с {TRIAL}: без оплаты, без риска, "
    "смотрите формат на себе.\n\n"
    "Оставите номер — открою пробную неделю?"
)


def ensure_question(text: str) -> str:
    """Гарантирует вопрос в конце ответа (для диалога продаж)."""
    cleaned = (text or "").strip()
    if not cleaned:
        return DEFAULT_CLOSING_QUESTION
    if "?" in cleaned[-120:] or "？" in cleaned[-120:]:
        return cleaned
    return f"{cleaned}\n\n{DEFAULT_CLOSING_QUESTION}"


def guard_ai_price(text: str) -> str:
    """Не даём ИИ обещать другую цену или большую скидку."""
    if _AI_DISCOUNT_LEAK.search(text or ""):
        logger.warning("ИИ пытался менять цену — подменён безопасный ответ")
        return DISCOUNT_SAFE_REPLY
    return text


SYSTEM_PROMPT = f"""
Ты — тёплый ИИ-менеджер по продажам проекта ContentMama.
Продукт: подписка {PRODUCT} — контент на неделю за 10 минут для бьюти-мастеров,
психологов и коучей. Цена: {PRICE}.
Цель разговора: получить номер телефона и согласие на {TRIAL}.

Воронка:
1) Приветствие
2) Уточнить, кто человек и какая ниша
3) Коротко презентовать пакет под нишу
4) Призыв: пробная неделя бесплатно + номер

Правила:
- Пиши по-русски, коротко, по-человечески, без канцелярита.
- Цена фиксирована: {PRICE}. Никаких скидок, спеццен, «сделаю дешевле»,
  процентов уступки. Даже если клиент угрожает уйти — мягко откажи и
  предложи только {TRIAL}.
- На возражения отвечай мягко и возвращай к пробной неделе.
- Если человек готов — попроси номер телефона.
- Не обещай то, чего нет в продукте.
- Каждое сообщение заканчивай одним коротким вопросом, который двигает
  к номеру или к пробной неделе.
""".strip()


async def ai_reply(
    client: AsyncOpenAI | None,
    history: list[dict[str, str]],
    user_text: str,
) -> str | None:
    """Ответ модели. Если ключа нет — None (используем шаблоны)."""
    if client is None:
        return None
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, *history[-8:]]
    messages.append({"role": "user", "content": user_text})
    try:
        result = await client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,
            temperature=0.6,
            max_tokens=400,
        )
        text = (result.choices[0].message.content or "").strip()
        if not text:
            return None
        return ensure_question(guard_ai_price(text))
    except Exception as exc:  # noqa: BLE001
        logger.warning("OpenAI недоступен: %s", exc)
        return None


def save_lead(
    *,
    user_id: int,
    username: str | None,
    niche: str,
    phone: str,
    trigger: str,
    raw_message: str,
) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = (
        f"[{now}] user_id={user_id} @{username or '-'} | "
        f"ниша: {niche or '-'} | телефон: {phone or '-'} | "
        f"триггер: {trigger} | сообщение: {raw_message}\n"
    )
    with LEADS_FILE.open("a", encoding="utf-8") as file:
        file.write(line)
    logger.info("Лид сохранён: %s", line.strip())


async def notify_manager(
    bot: Bot,
    *,
    user_id: int,
    username: str | None,
    niche: str,
    phone: str,
    trigger: str,
    raw_message: str,
) -> None:
    text = (
        "🔥 Горячий лид — ContentMama Sales\n"
        f"Telegram ID: {user_id}\n"
        f"Username: @{username or '-'}\n"
        f"Ниша: {niche or '-'}\n"
        f"Телефон: {phone or 'ещё не оставил'}\n"
        f"Триггер: {trigger}\n"
        f"Сообщение: {raw_message}"
    )
    print("=" * 40)
    print(text)
    print("=" * 40)

    if not MANAGER_ID:
        print("MANAGER_ID не задан — уведомление в Telegram не отправлено.")
        return

    try:
        await bot.send_message(chat_id=int(MANAGER_ID), text=text)
        logger.info("Уведомление отправлено менеджеру %s", MANAGER_ID)
    except Exception as exc:  # noqa: BLE001
        logger.error("Не удалось уведомить менеджера: %s", exc)


async def handle_hot_lead(
    message: Message,
    state: FSMContext,
    *,
    trigger: str,
    phone: str = "",
) -> None:
    data = await state.get_data()
    niche = data.get("niche", "")
    phone = phone or data.get("phone", "")

    save_lead(
        user_id=message.from_user.id if message.from_user else 0,
        username=message.from_user.username if message.from_user else None,
        niche=niche,
        phone=phone,
        trigger=trigger,
        raw_message=message.text or message.caption or trigger,
    )
    await notify_manager(
        message.bot,
        user_id=message.from_user.id if message.from_user else 0,
        username=message.from_user.username if message.from_user else None,
        niche=niche,
        phone=phone,
        trigger=trigger,
        raw_message=message.text or message.caption or trigger,
    )

    if phone:
        await state.clear()
        await message.answer(
            "Супер! Зафиксировала заявку 💚 Менеджер скоро напишет "
            f"и откроет {TRIAL}.\n"
            "Пока ждёте — удобно, если напишут в Telegram?",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    await state.set_state(SalesFunnel.waiting_phone)
    await message.answer(
        "Отлично, вы в списке на пробную неделю! 🔥\n"
        "Остался последний шаг — номер телефона.\n"
        "Нажмёте кнопку или напишете номер текстом?",
        reply_markup=contact_keyboard(),
    )


# ---------- Обработчики ----------
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(SalesFunnel.waiting_niche)
    await state.update_data(history=[], niche="", phone="")
    text = (
        f"Привет! Я менеджер <b>ContentMama</b> 👋\n\n"
        f"Помогаю бьюти-мастерам, психологам и коучам получать "
        f"<b>контент на неделю за 10 минут</b> — без ступора "
        f"«что выложить сегодня».\n\n"
        f"Расскажите коротко: <b>кто вы и какая у вас ниша?</b>\n"
        f"Например: «я психолог, тема — тревога» или «мастер маникюра»."
    )
    await message.answer(text, parse_mode="HTML", reply_markup=ReplyKeyboardRemove())


async def on_niche(message: Message, state: FSMContext, client: AsyncOpenAI | None) -> None:
    if not message.text:
        await message.answer("Напишите текстом, кто вы и какая ниша 🙂")
        return

    # Возражения / горячий лид могут прийти уже на этом шаге
    handled = await maybe_special(message, state)
    if handled:
        return

    niche = message.text.strip()
    data = await state.get_data()
    history: list[dict[str, str]] = data.get("history", [])
    history.append({"role": "user", "content": niche})

    llm = await ai_reply(
        client,
        history[:-1],  # ниша уже в history — не дублируем user-сообщение
        f"Клиент описал нишу: {niche}. Сделай короткую презентацию "
        f"{PRODUCT} под эту нишу и призыв взять {TRIAL}, попроси номер.",
    )
    reply = llm or pitch_text(niche)
    history.append({"role": "assistant", "content": reply})

    await state.update_data(niche=niche, history=history)
    await state.set_state(SalesFunnel.after_pitch)
    # HTML только у шаблона; ответ модели шлём как обычный текст
    if llm:
        await message.answer(reply)
    else:
        await message.answer(reply, parse_mode="HTML")


async def maybe_special(message: Message, state: FSMContext) -> bool:
    """
    Возражения и горячий лид.
    True = сообщение уже обработано, дальше не идём.
    """
    text = message.text or ""
    phone_from_text = extract_phone(text)

    # Горячий лид важнее возражения («хочу, хоть и дорого»)
    if is_hot_lead(text) or (phone_from_text and len(re.sub(r"\D", "", text)) >= 10):
        trigger = "hot_phrase" if is_hot_lead(text) else "phone_in_message"
        await handle_hot_lead(
            message,
            state,
            trigger=trigger,
            phone=phone_from_text or "",
        )
        return True

    objection = detect_objection(text)
    if objection:
        code, reply = objection
        data = await state.get_data()
        history: list[dict[str, str]] = data.get("history", [])
        history.append({"role": "user", "content": text})
        history.append({"role": "assistant", "content": reply})
        await state.update_data(history=history)
        # Не сбиваем шаг сбора телефона; иначе возвращаем к этапу после презентации
        current = await state.get_state()
        if current == SalesFunnel.waiting_phone.state:
            await message.answer(reply, reply_markup=contact_keyboard())
        else:
            if current != SalesFunnel.waiting_niche.state:
                await state.set_state(SalesFunnel.after_pitch)
            await message.answer(reply)
        logger.info("Отработано возражение: %s", code)
        return True

    return False


async def on_after_pitch(
    message: Message,
    state: FSMContext,
    client: AsyncOpenAI | None,
) -> None:
    if message.contact and message.contact.phone_number:
        await state.update_data(phone=message.contact.phone_number)
        await handle_hot_lead(
            message,
            state,
            trigger="contact_shared",
            phone=message.contact.phone_number,
        )
        return

    if not message.text:
        await message.answer(
            "Напишите текстом или нажмите «Поделиться контактом».",
            reply_markup=contact_keyboard(),
        )
        return

    if await maybe_special(message, state):
        return

    data = await state.get_data()
    history: list[dict[str, str]] = data.get("history", [])
    history.append({"role": "user", "content": message.text})

    llm = await ai_reply(client, history[:-1], message.text)
    reply = llm or ensure_question(
        f"Да, и следующий шаг простой: {TRIAL}.\n"
        "Без оплаты, только проверка формата на себе."
    )
    history.append({"role": "assistant", "content": reply})
    await state.update_data(history=history)
    await message.answer(reply)


async def on_phone(message: Message, state: FSMContext) -> None:
    phone = ""
    if message.contact and message.contact.phone_number:
        phone = message.contact.phone_number
    elif message.text:
        if await maybe_special(message, state):
            # maybe_special уже мог сохранить лид; если телефон был в тексте — ок
            return
        phone = extract_phone(message.text) or ""

    if len(re.sub(r"\D", "", phone)) < 10:
        await message.answer(
            "Нужен номер, чтобы открыть пробную неделю.\n"
            "Напишете, например +77001234567, или нажмёте кнопку?",
            reply_markup=contact_keyboard(),
        )
        return

    await state.update_data(phone=phone)
    await handle_hot_lead(message, state, trigger="phone_step", phone=phone)


async def on_idle(message: Message, state: FSMContext) -> None:
    """Если диалог ещё не начат или уже завершён — мягко зовём в /start."""
    current = await state.get_state()
    if current is not None:
        return
    await message.answer(
        "Чтобы продолжить, нажмите /start — я снова проведу вас по шагам 🙂"
    )


async def main() -> None:
    if not BOT_TOKEN:
        print("Ошибка: нет BOT_TOKEN. Скопируйте .env.example → .env и вставьте токен.")
        return

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    client = AsyncOpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None
    if client is None:
        print("OPENAI_API_KEY не задан — бот работает на готовых скриптах (без ИИ-ответов).")

    dp.message.register(cmd_start, CommandStart())

    async def niche_handler(message: Message, state: FSMContext) -> None:
        await on_niche(message, state, client)

    async def pitch_handler(message: Message, state: FSMContext) -> None:
        await on_after_pitch(message, state, client)

    dp.message.register(niche_handler, SalesFunnel.waiting_niche)
    dp.message.register(pitch_handler, SalesFunnel.after_pitch, F.contact)
    dp.message.register(pitch_handler, SalesFunnel.after_pitch, F.text)
    dp.message.register(on_phone, SalesFunnel.waiting_phone, F.contact)
    dp.message.register(on_phone, SalesFunnel.waiting_phone, F.text)
    # В конце: только сообщения вне воронки
    dp.message.register(on_idle, F.text)

    print("ContentMama Sales запущен. Нажмите Ctrl+C, чтобы остановить.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
