import asyncio
import json
import os
import re
import threading
import traceback
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
import discord
import httpx
from openai import AsyncOpenAI


def req_env(name: str, required: bool = True) -> str:
    val = os.environ.get(name, "").strip()
    if required and not val:
        raise RuntimeError(f"Missing required env var: {name}")
    return val


DISCORD_TOKEN = req_env("DISCORD_TOKEN", required=True)
GROQ_API_KEY = req_env("GROQ_API_KEY", required=True)
ALLOWED_USER_ID = int(req_env("ALLOWED_USER_ID", required=True))
raw_channel = req_env("TARGET_CHANNEL_ID", required=False)
TARGET_CHANNEL_ID = int(raw_channel) if raw_channel else None

http_client = httpx.AsyncClient(
    timeout=httpx.Timeout(12.0, connect=5.0),
    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
)

ai_client = AsyncOpenAI(
    api_key=GROQ_API_KEY,
    base_url="https://api.groq.com/openai/v1",
    http_client=http_client,
)

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
client = discord.Client(intents=intents)

SYS_MSG = (
    "أنت مساعد ذكاء اصطناعي خبير في إدارة وتنظيم سيرفرات ديسكورد.\n"
    "مهامك:\n"
    "1. تحليل بنية السيرفر (الأقسام، الرومات، الرتب، الصلاحيات) واقتراح إصلاحات وتحسينات عملية وواضحة.\n"
    "2. عند طلب المستخدم إنشاء أو تعديل أو حذف أقسام أو رومات أو رتب أو صلاحيات، استخدم الأدوات المتاحة (Tools) "
    "لتجهيز العملية؛ وسيقوم النظام بعرض رسالة تأكيد للمستخدم قبل التنفيذ الفعلي.\n"
    "3. إذا كان الطلب استشارياً أو تحليلاً أو اقتراح إصلاحات فقط، قدّم إجابة منظمة ومباشرة دون استدعاء أداة تعديل.\n"
    "4. اكتب بلغة واضحة ومباشرة ومختصرة."
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_category",
            "description": "إنشاء قسم (Category) جديد في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم القسم الجديد"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_channel",
            "description": "إنشاء روم كتابي أو صوتي داخل السيرفر، اختيارياً تحت قسم معين.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الروم"},
                    "channel_type": {
                        "type": "string",
                        "enum": ["text", "voice"],
                        "description": "نوع الروم: text للكتابي أو voice للصوتي",
                    },
                    "category_name": {
                        "type": "string",
                        "description": "اسم القسم الأب إن وجد (أو يتم إنشاؤه عند التنفيذ إذا لم يكن موجوداً)",
                    },
                },
                "required": ["name", "channel_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rename_channel",
            "description": "إعادة تسمية روم موجود في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "current_name": {"type": "string", "description": "الاسم الحالي للروم"},
                    "new_name": {"type": "string", "description": "الاسم الجديد للروم"},
                },
                "required": ["current_name", "new_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_channel",
            "description": "حذف روم موجود في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الروم المراد حذفه"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_role",
            "description": "إنشاء رتبة جديدة في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الرتبة"},
                    "mentionable": {"type": "boolean", "description": "هل يمكن منشن الرتبة"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_channel_lock",
            "description": "قفل أو فتح إرسال الرسائل للجميع (@everyone) في روم كتابي.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name": {"type": "string", "description": "اسم الروم الكتابي"},
                    "locked": {"type": "boolean", "description": "true لقفل الروم و false لفتحه"},
                },
                "required": ["channel_name", "locked"],
            },
        },
    },
]

active_model: str | None = None
model_lock = asyncio.Lock()
send_lock = asyncio.Lock()
history: deque[dict[str, str]] = deque(maxlen=6)
seen_q: deque[int] = deque(maxlen=500)
seen_s: set[int] = set()
pending_actions: dict[str, dict] = {}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        return


def run_health_server():
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


def is_dup(msg_id: int) -> bool:
    if msg_id in seen_s:
        return True
    if len(seen_q) == seen_q.maxlen:
        seen_s.discard(seen_q.popleft())
    seen_q.append(msg_id)
    seen_s.add(msg_id)
    return False


async def is_bot_reply(msg: discord.Message) -> bool:
    if not msg.reference or not client.user:
        return False
    ref = msg.reference.resolved
    if ref is None and msg.reference.message_id:
        try:
            ref = await msg.channel.fetch_message(msg.reference.message_id)
        except Exception:
            return False
    return bool(ref and ref.author and ref.author.id == client.user.id)


def strip_mention(txt: str, bot_id: int) -> str:
    cleaned = re.sub(rf"<@!?{bot_id}>", "", txt)
    return re.sub(r"\s+", " ", cleaned).strip()


def build_guild_snapshot(guild: discord.Guild) -> str:
    categories = [c.name for c in guild.categories]
    text_channels = [f"{c.name} (cat:{c.category.name if c.category else 'none'})" for c in guild.text_channels]
    voice_channels = [f"{c.name} (cat:{c.category.name if c.category else 'none'})" for c in guild.voice_channels]
    roles = [r.name for r in guild.roles if not r.is_default()]
    return (
        f"السيرفر: {guild.name} | الأعضاء: {guild.member_count}\n"
        f"الأقسام ({len(categories)}): {', '.join(categories[:25]) or 'لا يوجد'}\n"
        f"الرومات الكتابية ({len(text_channels)}): {', '.join(text_channels[:30]) or 'لا يوجد'}\n"
        f"الرومات الصوتية ({len(voice_channels)}): {', '.join(voice_channels[:25]) or 'لا يوجد'}\n"
        f"الرتب ({len(roles)}): {', '.join(roles[:25]) or 'لا يوجد'}"
    )


async def get_model() -> str:
    global active_model
    async with model_lock:
        if active_model:
            return active_model
        page = await ai_client.models.list()
        ids = [m.id for m in page.data if getattr(m, "id", None)]
        for kw in ("instant", "8b", "flash", "llama", "qwen", "gemma"):
            for mid in ids:
                low = mid.lower()
                if kw in low and "whisper" not in low and "guard" not in low:
                    active_model = mid
                    print(f"Admin bot model: {active_model}")
                    return active_model
        if ids:
            active_model = ids[0]
            return active_model
        raise RuntimeError("No Groq models available")


async def analyze_or_plan(guild: discord.Guild, prompt: str):
    global active_model
    model = await get_model()
    snapshot = build_guild_snapshot(guild)
    system_with_context = f"{SYS_MSG}\n\nحالة السيرفر الحالية:\n{snapshot}"
    messages = [{"role": "system", "content": system_with_context}, *history, {"role": "user", "content": prompt}]

    try:
        res = await ai_client.chat.completions.create(
            model=model,
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            max_tokens=450,
            temperature=0.35,
        )
    except Exception as exc:
        if "404" in str(exc) or "not exist" in str(exc).lower():
            async with model_lock:
                active_model = None
            retry_model = await get_model()
            res = await ai_client.chat.completions.create(
                model=retry_model,
                messages=messages,
                tools=TOOLS,
                tool_choice="auto",
                max_tokens=450,
                temperature=0.35,
            )
        else:
            raise

    choice = res.choices[0] if res.choices else None
    msg_obj = choice.message if choice else None
    text_out = (msg_obj.content or "").strip() if msg_obj else ""
    tool_calls = getattr(msg_obj, "tool_calls", None) or []

    parsed_calls = []
    for tc in tool_calls:
        fn_name = tc.function.name
        try:
            fn_args = json.loads(tc.function.arguments or "{}")
        except json.JSONDecodeError:
            fn_args = {}
        parsed_calls.append({"name": fn_name, "args": fn_args})

    return text_out, parsed_calls


def describe_action(call: dict) -> str:
    name = call["name"]
    args = call["args"]
    if name == "create_category":
        return f"• إنشاء قسم جديد باسم: **{args.get('name')}**"
    if name == "create_channel":
        ctype = "صوتي" if args.get("channel_type") == "voice" else "كتابي"
        cat = f" ضمن قسم **{args.get('category_name')}**" if args.get("category_name") else ""
        return f"• إنشاء روم {ctype} باسم: **{args.get('name')}**{cat}"
    if name == "rename_channel":
        return f"• إعادة تسمية الروم **{args.get('current_name')}** إلى **{args.get('new_name')}**"
    if name == "delete_channel":
        return f"• **حذف** الروم: **{args.get('name')}**"
    if name == "create_role":
        return f"• إنشاء رتبة جديدة باسم: **{args.get('name')}**"
    if name == "set_channel_lock":
        state = "قفل" if args.get("locked") else "فتح"
        return f"• **{state}** الروم الكتابي: **{args.get('channel_name')}**"
    return f"• تنفيذ إجراء: `{name}`"


async def execute_single_action(guild: discord.Guild, call: dict) -> str:
    name = call["name"]
    args = call["args"]

    if name == "create_category":
        cat_name = str(args.get("name", "")).strip()
        if not cat_name:
            return "تعذّر إنشاء القسم: الاسم فارغ."
        cat = await guild.create_category(name=cat_name)
        return f"تم إنشاء القسم: **{cat.name}**"

    if name == "create_channel":
        ch_name = str(args.get("name", "")).strip()
        ch_type = args.get("channel_type", "text")
        cat_name = str(args.get("category_name", "")).strip()
        if not ch_name:
            return "تعذّر إنشاء الروم: الاسم فارغ."

        parent = None
        if cat_name:
            parent = discord.utils.get(guild.categories, name=cat_name)
            if parent is None:
                parent = await guild.create_category(name=cat_name)

        if ch_type == "voice":
            ch = await guild.create_voice_channel(name=ch_name, category=parent)
            return f"تم إنشاء الروم الصوتي: **{ch.name}**"
        else:
            ch = await guild.create_text_channel(name=ch_name, category=parent)
            return f"تم إنشاء الروم الكتابي: **{ch.name}**"

    if name == "rename_channel":
        cur_name = str(args.get("current_name", "")).strip()
        new_name = str(args.get("new_name", "")).strip()
        ch = discord.utils.get(guild.channels, name=cur_name)
        if not ch or not new_name:
            return f"لم يتم العثور على الروم **{cur_name}**."
        await ch.edit(name=new_name)
        return f"تمت إعادة تسمية **{cur_name}** إلى **{new_name}**"

    if name == "delete_channel":
        ch_name = str(args.get("name", "")).strip()
        ch = discord.utils.get(guild.channels, name=ch_name)
        if not ch:
            return f"لم يتم العثور على الروم **{ch_name}**."
        await ch.delete()
        return f"تم حذف الروم: **{ch_name}**"

    if name == "create_role":
        role_name = str(args.get("name", "")).strip()
        mentionable = bool(args.get("mentionable", False))
        if not role_name:
            return "تعذّر إنشاء الرتبة: الاسم فارغ."
        role = await guild.create_role(name=role_name, mentionable=mentionable)
        return f"تم إنشاء الرتبة: **{role.name}**"

    if name == "set_channel_lock":
        ch_name = str(args.get("channel_name", "")).strip()
        locked = bool(args.get("locked", True))
        ch = discord.utils.get(guild.text_channels, name=ch_name)
        if not ch:
            return f"لم يتم العثور على الروم الكتابي **{ch_name}**."
        overwrite = ch.overwrites_for(guild.default_role)
        overwrite.send_messages = False if locked else None
        await ch.set_permissions(guild.default_role, overwrite=overwrite)
        return f"تم {'قفل' if locked else 'فتح'} الروم: **{ch.name}**"

    return f"إجراء غير معروف: {name}"


class ConfirmView(discord.ui.View):
    def __init__(self, action_id: str, requester_id: int, timeout: float = 60.0):
        super().__init__(timeout=timeout)
        self.action_id = action_id
        self.requester_id = requester_id
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("هذا التأكيد مخصص لصاحب الأمر فقط.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        pending_actions.pop(self.action_id, None)
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(content="انتهت مهلة التأكيد وتم إلغاء العملية.", view=self)
            except Exception:
                pass

    @discord.ui.button(label="تأكيد التنفيذ", style=discord.ButtonStyle.success)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="جاري تنفيذ الأوامر المعتمدة...", view=self)

        data = pending_actions.pop(self.action_id, None)
        if not data or not interaction.guild:
            await interaction.followup.send("انتهت صلاحية هذا الطلب.", ephemeral=True)
            return

        results = []
        for call in data["calls"]:
            try:
                res = await execute_single_action(interaction.guild, call)
                results.append(f"• {res}")
            except discord.Forbidden:
                results.append(f"• لا أملك صلاحية كافية لتنفيذ: `{call['name']}`")
            except Exception as exc:
                results.append(f"• خطأ أثناء تنفيذ `{call['name']}`: {exc}")

        summary = "تم الانتهاء من التنفيذ:\n" + "\n".join(results)
        await interaction.followup.send(summary[:1950])

    @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.danger)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        pending_actions.pop(self.action_id, None)
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="تم إلغاء التنفيذ بناءً على طلبك.", view=self)


@client.event
async def on_ready():
    print(f"Admin AI Bot ready: {client.user} (ID: {client.user.id})")


@client.event
async def on_message(msg: discord.Message):
    if msg.author.bot or not client.user or not msg.guild:
        return
    if TARGET_CHANNEL_ID and msg.channel.id != TARGET_CHANNEL_ID:
        return
    if msg.author.id != ALLOWED_USER_ID:
        return
    if not (client.user in msg.mentions or await is_bot_reply(msg)):
        return

    prompt = strip_mention(msg.content, client.user.id)
    if not prompt or is_dup(msg.id):
        return

    async with send_lock:
        try:
            async with msg.channel.typing():
                text_out, calls = await asyncio.wait_for(analyze_or_plan(msg.guild, prompt), timeout=15)

            if calls:
                action_id = str(uuid.uuid4())[:8]
                pending_actions[action_id] = {"calls": calls}
                lines = [describe_action(c) for c in calls]
                body = (
                    f"{text_out + '\n\n' if text_out else ''}"
                    f"**يرجى تأكيد تنفيذ الإجراءات التالية في السيرفر:**\n"
                    + "\n".join(lines)
                )
                view = ConfirmView(action_id=action_id, requester_id=msg.author.id, timeout=60.0)
                sent_msg = await msg.reply(body[:1950], view=view, mention_author=False)
                view.message = sent_msg
                return

            reply = text_out or "لم أتمكن من صياغة رد واضح، يرجى إعادة صياغة الطلب."
            history.append({"role": "user", "content": prompt})
            history.append({"role": "assistant", "content": reply})

            for i in range(0, len(reply), 1900):
                part = reply[i : i + 1900]
                if i == 0:
                    await msg.reply(part, mention_author=False)
                else:
                    await msg.channel.send(part)

        except asyncio.TimeoutError:
            await msg.reply("استغرق التحليل وقتاً أطول من المعتاد، يرجى المحاولة مرة أخرى.", mention_author=False)
        except Exception as exc:
            print(f"Error on message {msg.id}: {exc}")
            traceback.print_exc()
            await msg.reply("حدث خطأ أثناء معالجة الطلب، راجع السجلات للتفاصيل.", mention_author=False)


if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    client.run(DISCORD_TOKEN, reconnect=True)
