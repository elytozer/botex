"""Bot de agendamento para Telegram (python-telegram-bot v21 + SQLite + IA opcional)."""
import html
import logging
import os
from datetime import date, datetime, timedelta, time as dtime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()  # antes de importar módulos que leem variáveis de ambiente

import ai  # noqa: E402
from db import Database, SlotTaken  # noqa: E402
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update  # noqa: E402
from telegram.constants import ChatAction, ParseMode  # noqa: E402
from telegram.error import NetworkError  # noqa: E402
from telegram.ext import (  # noqa: E402
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    filters,
)

# ------------------------------------------------------------------ configuração
TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
# Quem só RECEBE avisos de agendamento/cancelamento (sem poderes de admin). Aceita também ID de grupo.
NOTIFY_IDS = {int(x) for x in os.getenv("NOTIFY_IDS", "").replace(" ", "").split(",") if x}
TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Sao_Paulo"))
WORK_START = dtime.fromisoformat(os.getenv("WORK_START", "09:00"))
WORK_END = dtime.fromisoformat(os.getenv("WORK_END", "18:00"))
SLOT_MINUTES = int(os.getenv("SLOT_MINUTES", "30"))
WORK_DAYS = {int(x) for x in os.getenv("WORK_DAYS", "0,1,2,3,4").split(",")}  # 0 = segunda
DAYS_AHEAD = int(os.getenv("DAYS_AHEAD", "14"))
MAX_ACTIVE_PER_USER = int(os.getenv("MAX_ACTIVE_PER_USER", "2"))
REMINDER_MINUTES = int(os.getenv("REMINDER_MINUTES", "60"))
DB_PATH = os.getenv("DB_PATH", "data/agenda.db")
BACKUP_DIR = Path(os.getenv("BACKUP_DIR", "data/backups"))
BACKUPS_TO_KEEP = 14

DIAS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
DIAS_FULL = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]
ISO = "%Y-%m-%dT%H:%M"
PERIODS = {"morning": (dtime(0, 0), dtime(12, 0)), "afternoon": (dtime(12, 0), dtime(18, 0)), "evening": (dtime(18, 0), dtime(23, 59))}
NO_SLOTS = "Não há horários livres nos próximos dias."

# ------------------------------------------------------------------ logging
Path("logs").mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        RotatingFileHandler("logs/bot.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
# O httpx loga a URL completa das requisições, que contém o token do bot.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("agendabot")

db: Database  # criado em main()


# ------------------------------------------------------------------ utilidades
def now_local() -> datetime:
    return datetime.now(TZ).replace(tzinfo=None)


def fmt(starts_at: str) -> str:
    d = datetime.fromisoformat(starts_at)
    return f"{DIAS[d.weekday()]} {d:%d/%m} às {d:%H:%M}"


def mention(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def slots_for(day: date) -> list[str]:
    if day.weekday() not in WORK_DAYS:
        return []
    cur = datetime.combine(day, WORK_START)
    end = datetime.combine(day, WORK_END)
    out = []
    while cur + timedelta(minutes=SLOT_MINUTES) <= end:
        out.append(cur.strftime(ISO))
        cur += timedelta(minutes=SLOT_MINUTES)
    return out


def free_slots(day: date) -> list[str]:
    taken = db.taken_slots(day.isoformat())
    now = now_local().strftime(ISO)
    return [s for s in slots_for(day) if s not in taken and s > now]


def filter_period(slots: list[str], period: str | None) -> list[str]:
    if not period:
        return slots
    lo, hi = PERIODS[period]
    return [s for s in slots if lo <= datetime.fromisoformat(s).time() < hi]


def day_buttons(old_id: int | None = None) -> InlineKeyboardMarkup | None:
    """Botões de dias com vaga. Com old_id, o fluxo é de remarcação."""
    suffix = f":{old_id}" if old_id else ""
    today = now_local().date()
    rows, row = [], []
    for i in range(DAYS_AHEAD + 1):
        d = today + timedelta(days=i)
        if free_slots(d):
            row.append(InlineKeyboardButton(f"{DIAS[d.weekday()]} {d:%d/%m}", callback_data=f"d:{d.isoformat()}{suffix}"))
            if len(row) == 3:
                rows.append(row)
                row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows) if rows else None


def slot_keyboard(slots: list[str], old_id: int | None = None) -> InlineKeyboardMarkup:
    prefix = f"r:{old_id}:" if old_id else "t:"
    rows = [
        [InlineKeyboardButton(s[11:], callback_data=prefix + s) for s in slots[i : i + 4]]
        for i in range(0, len(slots), 4)
    ]
    if not old_id:
        rows.append([InlineKeyboardButton("⬅️ Voltar", callback_data="back")])
    return InlineKeyboardMarkup(rows)


def next_view() -> tuple[str, InlineKeyboardMarkup | None]:
    a = db.next_up(now_local().date().isoformat())
    if not a:
        return "✅ Nenhum cliente na fila.", None
    text = f"👤 Próximo: {mention(a['user_id'], a['user_name'])}\n🕒 {fmt(a['starts_at'])}"
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📣 Chamar", callback_data=f"call:{a['id']}"),
                InlineKeyboardButton("✅ Concluir", callback_data=f"done:{a['id']}"),
            ],
            [InlineKeyboardButton("🚫 Cancelar agendamento", callback_data=f"adm:{a['id']}")],
        ]
    )
    return text, kb


async def notify_admins(ctx: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Avisa admins e destinatários extras. Uma falha com um não impede os outros."""
    for chat_id in sorted(ADMIN_IDS | NOTIFY_IDS):
        try:
            await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("Falha ao notificar %s: %s", chat_id, e)


async def send_mine(msg, mine) -> None:
    if not mine:
        await msg.reply_text("Você não tem agendamentos. Use /agendar ou escreva o que precisa.")
        return
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"❌ Cancelar {fmt(a['starts_at'])}", callback_data=f"c:{a['id']}")] for a in mine]
    )
    text = "Seus agendamentos:\n" + "\n".join(f"• {fmt(a['starts_at'])}" for a in mine)
    await msg.reply_text(text, reply_markup=kb)


# ------------------------------------------------------------------ comandos
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    lines = ["Olá! Eu cuido dos seus agendamentos."]
    if ai.AI_ENABLED:
        lines += ["Pode escrever normalmente, por exemplo: “quero marcar sexta à tarde”."]
    lines += ["", "/agendar – marcar um horário", "/meus – ver (e cancelar) meus agendamentos"]
    if is_admin(update.effective_user.id):
        lines += [
            "",
            "Administrador:",
            "/proximo – chamar o próximo cliente",
            "/agenda [AAAA-MM-DD] – ver a agenda do dia",
        ]
    await update.message.reply_text("\n".join(lines))


async def meuid(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Seu ID: {update.effective_user.id}")


async def agendar(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if len(db.active_by_user(uid, now_local().strftime(ISO))) >= MAX_ACTIVE_PER_USER:
        await update.message.reply_text(
            f"Você já tem {MAX_ACTIVE_PER_USER} agendamentos ativos. Use /meus para ver ou cancelar."
        )
        return
    kb = day_buttons()
    if not kb:
        await update.message.reply_text(NO_SLOTS)
        return
    await update.message.reply_text("Escolha o dia:", reply_markup=kb)


async def meus(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    mine = db.active_by_user(update.effective_user.id, now_local().strftime(ISO))
    await send_mine(update.message, mine)


async def proximo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    text, kb = next_view()
    await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def agenda(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    try:
        day = date.fromisoformat(ctx.args[0]) if ctx.args else now_local().date()
    except ValueError:
        await update.message.reply_text("Use o formato AAAA-MM-DD, ex.: /agenda 2026-12-01")
        return
    items = db.day_agenda(day.isoformat())
    if not items:
        await update.message.reply_text(f"Sem agendamentos em {day:%d/%m/%Y}.")
        return
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"🚫 {a['starts_at'][11:]} {a['user_name']}", callback_data=f"adm:{a['id']}")]
            for a in items
        ]
    )
    lines = [f"📅 {DIAS[day.weekday()]} {day:%d/%m/%Y}"]
    lines += [f"{a['starts_at'][11:]} – {html.escape(a['user_name'])}" for a in items]
    lines.append("\n(toque em um nome para cancelar)")
    await update.message.reply_text("\n".join(lines), reply_markup=kb, parse_mode=ParseMode.HTML)


# ------------------------------------------------------------------ IA: mensagens em texto livre
def pick_appointment(mine, old_date: date | None, old_time: dtime | None):
    """Descobre a qual agendamento ativo o cliente se refere (ou None)."""
    if len(mine) == 1:
        return mine[0]
    if not (old_date or old_time):
        return None
    found = [
        a
        for a in mine
        if (not old_date or a["starts_at"][:10] == old_date.isoformat())
        and (not old_time or a["starts_at"][11:] == old_time.strftime("%H:%M"))
    ]
    return found[0] if len(found) == 1 else None


async def offer_slots(msg, r: dict, old_id: int | None = None) -> None:
    """Transforma data/hora/período pedidos em botões. O cliente sempre confirma com um toque."""
    day, want_time, period = r["date"], r["time"], r["period"]
    today = now_local().date()
    suffix = f":{old_id}" if old_id else ""

    if day is None or day < today or day > today + timedelta(days=DAYS_AHEAD):
        kb = day_buttons(old_id)
        text = "Para qual dia?" if day is None else f"Só consigo agendar nos próximos {DAYS_AHEAD} dias. Escolha o dia:"
        await msg.reply_text(text if kb else NO_SLOTS, reply_markup=kb)
        return

    free = free_slots(day)
    prefix = ""
    if want_time:
        want = datetime.combine(day, want_time).strftime(ISO)
        if want in free:
            cb = f"r:{old_id}:{want}" if old_id else f"t:{want}"
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Confirmar", callback_data=cb),
                        InlineKeyboardButton("Outros horários", callback_data=f"d:{day.isoformat()}{suffix}"),
                    ]
                ]
            )
            verbo = "remarcar para" if old_id else "agendar"
            await msg.reply_text(f"Posso {verbo} {fmt(want)}?", reply_markup=kb)
            return
        prefix = "Esse horário não está livre. "

    slots = filter_period(free, period) or free
    if not slots:
        kb = day_buttons(old_id)
        await msg.reply_text(f"Sem horários em {day:%d/%m}. " + ("Estes dias têm vaga:" if kb else NO_SLOTS), reply_markup=kb)
        return
    await msg.reply_text(
        f"{prefix}Horários livres em {DIAS[day.weekday()]} {day:%d/%m}:", reply_markup=slot_keyboard(slots, old_id)
    )


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.message, update.effective_user
    now = now_local()
    mine = db.active_by_user(user.id, now.strftime(ISO))
    await msg.chat.send_action(ChatAction.TYPING)

    r = await ai.interpret(
        user.id,
        msg.text,
        {
            "today": now.date().isoformat(),
            "weekday": DIAS_FULL[now.weekday()],
            "tz": str(TZ),
            "work_hours": f"{WORK_START:%H:%M} às {WORK_END:%H:%M}, nos dias: " + ", ".join(DIAS[d] for d in sorted(WORK_DAYS)),
            "slot": SLOT_MINUTES,
            "mine": "; ".join(f"{a['starts_at'].replace('T', ' ')} ({DIAS[datetime.fromisoformat(a['starts_at']).weekday()]})" for a in mine) or "nenhum",
        },
    )

    # IA indisponível (sem chave, cota, erro, pausa): o bot continua útil por botões.
    if r is None:
        kb = day_buttons()
        await msg.reply_text(
            "Não consegui interpretar agora. Escolha o dia para agendar, ou use /meus para ver ou cancelar:"
            if kb
            else "Não consegui interpretar agora. Use /meus para ver ou cancelar seus agendamentos.",
            reply_markup=kb,
        )
        return

    intent = r["intent"]
    if intent in ("book", "availability"):
        if intent == "book" and len(mine) >= MAX_ACTIVE_PER_USER:
            await msg.reply_text(f"Você já tem {MAX_ACTIVE_PER_USER} agendamentos ativos. Para trocar, peça para remarcar ou cancele um.")
            await send_mine(msg, mine)
            return
        await offer_slots(msg, r)

    elif intent == "reschedule":
        if not mine:
            await msg.reply_text("Você não tem agendamento para remarcar. Use /agendar.")
            return
        old = pick_appointment(mine, r["old_date"], r["old_time"])
        if old is None:
            await msg.reply_text("Qual agendamento você quer remarcar? Me diga o dia e a hora dele.")
            return
        await offer_slots(msg, r, old_id=old["id"])

    elif intent == "cancel":
        if not mine:
            await msg.reply_text("Você não tem agendamentos ativos.")
            return
        old = pick_appointment(mine, r["old_date"] or r["date"], r["old_time"] or r["time"])
        if old is None:
            await send_mine(msg, mine)
            return
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"❌ Cancelar {fmt(old['starts_at'])}", callback_data=f"c:{old['id']}")]])
        await msg.reply_text("Confirma o cancelamento?", reply_markup=kb)

    elif intent == "list":
        await send_mine(msg, mine)

    elif intent == "human":
        if not (ADMIN_IDS | NOTIFY_IDS):
            await msg.reply_text("No momento não há atendente disponível. Tente mais tarde.")
            return
        await notify_admins(ctx, f"🙋 {mention(user.id, user.full_name)} pediu atendimento humano:\n“{html.escape(msg.text[:500])}”")
        await msg.reply_text("Certo! Avisei o atendimento, já te respondem por aqui.")

    else:  # info / other
        await msg.reply_text(r["reply"] or "Posso ajudar a marcar, remarcar ou cancelar um horário. Como posso ajudar?")


# ------------------------------------------------------------------ botões
async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    action, _, arg = q.data.partition(":")
    user = q.from_user

    # ---- cliente: escolher dia
    if action == "back":
        kb = day_buttons()
        await q.edit_message_text("Escolha o dia:" if kb else NO_SLOTS, reply_markup=kb)

    elif action == "d":
        day_s, _, old_s = arg.partition(":")
        old_id = int(old_s) if old_s else None
        day = date.fromisoformat(day_s)
        slots = free_slots(day)
        if not slots:
            back = None if old_id else InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Voltar", callback_data="back")]])
            await q.edit_message_text("Esse dia não tem mais horários.", reply_markup=back)
            return
        await q.edit_message_text(
            f"Horários livres em {DIAS[day.weekday()]} {day:%d/%m}:", reply_markup=slot_keyboard(slots, old_id)
        )

    # ---- cliente: confirmar horário
    elif action == "t":
        day = date.fromisoformat(arg[:10])
        if len(db.active_by_user(user.id, now_local().strftime(ISO))) >= MAX_ACTIVE_PER_USER:
            await q.edit_message_text("Você atingiu o limite de agendamentos ativos. Use /meus.")
            return
        if arg not in free_slots(day):
            await q.edit_message_text("Esse horário não está mais disponível. Use /agendar.")
            return
        try:
            db.book(user.id, user.full_name, arg)
        except SlotTaken:
            await q.edit_message_text("😕 Esse horário acabou de ser ocupado. Use /agendar para escolher outro.")
            return
        await q.edit_message_text(f"✅ Agendado para {fmt(arg)}.\nPara cancelar, use /meus.")
        await notify_admins(ctx, f"🆕 Novo agendamento: {mention(user.id, user.full_name)}\n🕒 {fmt(arg)}")

    # ---- cliente: remarcar (agenda o novo e só então libera o antigo)
    elif action == "r":
        old_s, _, slot = arg.partition(":")
        old = db.get(int(old_s))
        if not old or old["user_id"] != user.id or old["status"] != "scheduled":
            await q.edit_message_text("Esse agendamento não está mais ativo. Use /meus.")
            return
        if slot not in free_slots(date.fromisoformat(slot[:10])):
            await q.edit_message_text("Esse horário não está mais disponível. Peça para remarcar de novo.")
            return
        try:
            db.book(user.id, user.full_name, slot)
        except SlotTaken:
            await q.edit_message_text("😕 Esse horário acabou de ser ocupado. Peça para remarcar de novo.")
            return
        db.cancel(old["id"], "client")
        await q.edit_message_text(f"🔁 Remarcado: {fmt(old['starts_at'])} → {fmt(slot)}.")
        await notify_admins(
            ctx,
            f"🔁 Remarcação: {mention(user.id, user.full_name)}\n❌ {fmt(old['starts_at'])} (liberado)\n🆕 {fmt(slot)}",
        )

    # ---- cliente: cancelar o próprio agendamento
    elif action == "c":
        a = db.get(int(arg))
        if not a or a["user_id"] != user.id or a["status"] != "scheduled":
            await q.edit_message_text("Esse agendamento não está mais ativo.")
            return
        db.cancel(a["id"], "client")
        await q.edit_message_text(f"Cancelado: {fmt(a['starts_at'])}.")
        await notify_admins(
            ctx, f"❌ Cancelamento: {mention(a['user_id'], a['user_name'])}\n🕒 {fmt(a['starts_at'])} (horário liberado)"
        )

    # ---- admin
    elif action in ("call", "done", "adm"):
        if not is_admin(user.id):
            return
        a = db.get(int(arg))
        if not a or a["status"] != "scheduled":
            text, kb = next_view()
            await q.edit_message_text(
                "Esse agendamento não está mais ativo.\n\n" + text, reply_markup=kb, parse_mode=ParseMode.HTML
            )
            return

        if action == "call":
            try:
                await ctx.bot.send_message(a["user_id"], "🔔 Chegou a sua vez! Pode entrar.")
                note = "📣 Cliente chamado."
            except Exception:
                log.exception("Falha ao chamar cliente %s", a["user_id"])
                note = "⚠️ Não consegui avisar o cliente (talvez ele tenha bloqueado o bot)."
            text, kb = next_view()
            await q.edit_message_text(f"{note}\n\n{text}", reply_markup=kb, parse_mode=ParseMode.HTML)

        elif action == "done":
            db.finish(a["id"])
            text, kb = next_view()
            await q.edit_message_text(f"✅ Concluído.\n\n{text}", reply_markup=kb, parse_mode=ParseMode.HTML)

        else:  # adm = admin cancela
            db.cancel(a["id"], "admin")
            try:
                await ctx.bot.send_message(
                    a["user_id"],
                    f"⚠️ Seu agendamento de {fmt(a['starts_at'])} foi cancelado pelo atendimento. "
                    "Use /agendar para remarcar.",
                )
            except Exception:
                log.exception("Falha ao avisar cliente %s do cancelamento", a["user_id"])
            await q.edit_message_text(f"🚫 Cancelado: {fmt(a['starts_at'])} – cliente avisado.")


# ------------------------------------------------------------------ tarefas agendadas
async def send_reminders(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    now = now_local()
    until = now + timedelta(minutes=REMINDER_MINUTES)
    for a in db.due_reminders(now.strftime(ISO), until.strftime(ISO)):
        try:
            await ctx.bot.send_message(a["user_id"], f"⏰ Lembrete: seu horário é {fmt(a['starts_at'])}.")
        except Exception:
            log.warning("Não foi possível enviar lembrete ao usuário %s", a["user_id"])
        db.mark_reminded(a["id"])  # marca sempre, para não tentar para sempre


async def daily_backup(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    dest = BACKUP_DIR / f"agenda-{now_local():%Y-%m-%d}.db"
    db.backup(str(dest))
    for old in sorted(BACKUP_DIR.glob("agenda-*.db"))[:-BACKUPS_TO_KEEP]:
        old.unlink(missing_ok=True)
    log.info("Backup gerado: %s", dest)


# ------------------------------------------------------------------ erros
async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(ctx.error, NetworkError):  # o polling já se recupera sozinho
        log.warning("Erro de rede: %s", ctx.error)
        return
    log.error("Erro não tratado", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_chat:
        try:
            await ctx.bot.send_message(update.effective_chat.id, "Ops, algo deu errado. Tente novamente.")
        except Exception:
            pass
    await notify_admins(ctx, f"⚠️ Erro no bot: <code>{html.escape(repr(ctx.error))[:500]}</code>")


# ------------------------------------------------------------------ main
def main() -> None:
    global db
    db = Database(DB_PATH)

    app = Application.builder().token(TOKEN).defaults(Defaults(tzinfo=TZ)).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("meuid", meuid))
    app.add_handler(CommandHandler("agendar", agendar))
    app.add_handler(CommandHandler(["meus", "cancelar"], meus))
    app.add_handler(CommandHandler("proximo", proximo))
    app.add_handler(CommandHandler("agenda", agenda))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))
    app.add_error_handler(on_error)

    app.job_queue.run_repeating(send_reminders, interval=60, first=10)
    app.job_queue.run_daily(daily_backup, time=dtime(3, 0, tzinfo=TZ))

    log.info("Bot iniciado. IA: %s", f"ligada ({ai.MODEL})" if ai.AI_ENABLED else "desligada")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
