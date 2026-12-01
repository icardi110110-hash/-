import asyncio
import datetime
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
    timeout=httpx.Timeout(15.0, connect=5.0),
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
intents.members = True
client = discord.Client(intents=intents)

SYS_MSG = (
    "أنت مساعد ذكاء اصطناعي متقدم لإدارة وتنظيم سيرفرات ديسكورد.\n"
    "مهامك:\n"
    "1. تحليل بنية السيرفر (الأقسام، الرومات، الرتب، الصلاحيات، والأعضاء) واقتراح إصلاحات وتحسينات عملية.\n"
    "2. عند طلب المستخدم تنفيذ أي إجراء إداري (إنشاء/تعديل/نقل/حذف أقسام أو رومات، إدارة رتب، منح/سحب رتب، "
    "إرسال إعلانات، مسح رسائل، أو معاقبة أعضاء)، استخدم الأدوات المتاحة (Tools) لتجهيز العملية؛ "
    "وسيعرض النظام رسالة تأكيد بأزرار للمستخدم قبل التنفيذ الفعلي.\n"
    "3. يمكنك استدعاء أكثر من أداة في طلب واحد إذا طلب المستخدم سلسلة خطوات معاً.\n"
    "4. إذا كان الطلب استشارياً أو تحليلاً فقط، قدّم إجابة منظمة ومباشرة دون استدعاء أدوات التعديل.\n"
    "5. اكتب باللغة العربية الفصحى الواضحة والمختصرة."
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
            "name": "delete_category",
            "description": "حذف قسم (Category) من السيرفر، مع خيار حذف الرومات الموجودة داخله.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم القسم المراد حذفه"},
                    "delete_channels": {
                        "type": "boolean",
                        "description": "هل يتم حذف الرومات التي بداخل القسم أيضاً؟ الافتراضي false",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_channel",
            "description": "إنشاء روم كتابي أو صوتي في السيرفر، اختيارياً تحت قسم معين.",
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
                        "description": "اسم القسم الأب (يُنشأ تلقائياً إذا لم يكن موجوداً)",
                    },
                    "topic": {
                        "type": "string",
                        "description": "وصف الروم الكتابي (اختياري)",
                    },
                },
                "required": ["name", "channel_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_channel",
            "description": "تعديل إعدادات روم موجود (تغيير الاسم، الوصف، التباطؤ slowmode، أو حد الأعضاء في الصوت).",
            "parameters": {
                "type": "object",
                "properties": {
                    "current_name": {"type": "string", "description": "الاسم الحالي للروم"},
                    "new_name": {"type": "string", "description": "الاسم الجديد للروم (اختياري)"},
                    "topic": {"type": "string", "description": "الوصف الجديد للروم الكتابي (اختياري)"},
                    "slowmode_delay": {
                        "type": "integer",
                        "description": "تأخير الإرسال بالثواني من 0 إلى 21600 للروم الكتابي (اختياري)",
                    },
                    "user_limit": {
                        "type": "integer",
                        "description": "الحد الأقصى للأعضاء من 0 إلى 99 في الروم الصوتي (اختياري)",
                    },
                },
                "required": ["current_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_channel",
            "description": "نقل روم كتابي أو صوتي إلى قسم (Category) آخر أو إخراجه من الأقسام.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name": {"type": "string", "description": "اسم الروم المراد نقله"},
                    "target_category": {
                        "type": "string",
                        "description": "اسم القسم الهدف (أو 'none' لإخراجه بدون قسم)",
                    },
                },
                "required": ["channel_name", "target_category"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_channel",
            "description": "حذف روم كتابي أو صوتي موجود في السيرفر.",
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
    {
        "type": "function",
        "function": {
            "name": "create_role",
            "description": "إنشاء رتبة جديدة في السيرفر مع خيارات اللون والمنشن والعرض المنفصل.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الرتبة"},
                    "hex_color": {
                        "type": "string",
                        "description": "لون الرتبة بصيغة HEX مثل #FF5733 (اختياري)",
                    },
                    "hoist": {
                        "type": "boolean",
                        "description": "هل تظهر الرتبة منفصلة في قائمة الأعضاء؟",
                    },
                    "mentionable": {
                        "type": "boolean",
                        "description": "هل يمكن منشن الرتبة؟",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_role",
            "description": "تعديل اسم أو لون أو إعدادات رتبة موجودة في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "current_name": {"type": "string", "description": "الاسم الحالي للرتبة"},
                    "new_name": {"type": "string", "description": "الاسم الجديد للرتبة (اختياري)"},
                    "hex_color": {"type": "string", "description": "اللون الجديد بصيغة HEX مثل #3498DB (اختياري)"},
                    "hoist": {"type": "boolean", "description": "عرض الرتبة بشكل منفصل (اختياري)"},
                    "mentionable": {"type": "boolean", "description": "السماح بمنشن الرتبة (اختياري)"},
                },
                "required": ["current_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_role",
            "description": "حذف رتبة موجودة من السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الرتبة المراد حذفها"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "assign_role",
            "description": "منح رتبة معينة لعضو في السيرفر عبر اسمه أو اسم المستخدم أو ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_query": {"type": "string", "description": "اسم العضو أو اليوزرنيم أو ID"},
                    "role_name": {"type": "string", "description": "اسم الرتبة المراد منحها"},
                },
                "required": ["member_query", "role_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_role",
            "description": "سحب رتبة معينة من عضو في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_query": {"type": "string", "description": "اسم العضو أو اليوزرنيم أو ID"},
                    "role_name": {"type": "string", "description": "اسم الرتبة المراد سحبها"},
                },
                "required": ["member_query", "role_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_announcement",
            "description": "إرسال رسالة إدارية أو إعلان إلى روم كتابي محدد.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name": {"type": "string", "description": "اسم الروم الكتابي المستهدف"},
                    "message": {"type": "string", "description": "نص الرسالة أو الإعلان"},
                },
                "required": ["channel_name", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "purge_messages",
            "description": "حذف عدد محدد من آخر الرسائل في روم كتابي (من 1 إلى 100).",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name": {"type": "string", "description": "اسم الروم الكتابي"},
                    "limit": {"type": "integer", "description": "عدد الرسائل المراد حذفها (1 إلى 100)"},
                },
                "required": ["channel_name", "limit"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "timeout_member",
            "description": "إعطاء إسكات مؤقت (Timeout) لعضو بالدقائق أو إزالته (0 لإزالة التايم آوت).",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_query": {"type": "string", "description": "اسم العضو أو اليوزرنيم أو ID"},
                    "minutes": {
                        "type": "integer",
                        "description": "مدة التايم آوت بالدقائق (ضع 0 لإلغاء التايم آوت)",
                    },
                    "reason": {"type": "string", "description": "سبب الإجراء (اختياري)"},
                },
                "required": ["member_query", "minutes"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "kick_or_ban_member",
            "description": "طرد (kick) أو حظر (ban) عضو من السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_query": {"type": "string", "description": "اسم العضو أو اليوزرنيم أو ID"},
                    "action": {
                        "type": "string",
                        "enum": ["kick", "ban"],
                        "description": "نوع الإجراء: kick للطرد أو ban للحظر",
                    },
                    "reason": {"type": "string", "description": "سبب الطرد أو الحظر (اختياري)"},
                },
                "required": ["member_query", "action"],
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


def parse_hex_color(hex_str: str | None) -> discord.Color | None:
    if not hex_str:
        return None
    cleaned = hex_str.strip().lstrip("#")
    if len(cleaned) != 6:
        return None
    try:
        return discord.Color(int(cleaned, 16))
    except ValueError:
        return None


def find_member(guild: discord.Guild, query: str) -> discord.Member | None:
    q = re.sub(r"[<@!>]", "", query.strip()).lower()
    if not q:
        return None
    if q.isdigit():
        m = guild.get_member(int(q))
        if m:
            return m
    for m in guild.members:
        if m.name.lower() == q or m.display_name.lower() == q:
            return m
    for m in guild.members:
        if q in m.name.lower() or q in m.display_name.lower():
            return m
    return None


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
        for kw in ("70b", "versatile", "instant", "llama", "qwen", "flash", "8b"):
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
            max_tokens=600,
            temperature=0.3,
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
                max_tokens=600,
                temperature=0.3,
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
    if name == "delete_category":
        extra = " مع حذف جميع الرومات بداخله" if args.get("delete_channels") else ""
        return f"• **حذف** القسم: **{args.get('name')}**{extra}"
    if name == "create_channel":
        ctype = "صوتي" if args.get("channel_type") == "voice" else "كتابي"
        cat = f" ضمن قسم **{args.get('category_name')}**" if args.get("category_name") else ""
        return f"• إنشاء روم {ctype} باسم: **{args.get('name')}**{cat}"
    if name == "edit_channel":
        return f"• تعديل إعدادات الروم: **{args.get('current_name')}**"
    if name == "move_channel":
        return f"• نقل الروم **{args.get('channel_name')}** إلى قسم **{args.get('target_category')}**"
    if name == "delete_channel":
        return f"• **حذف** الروم: **{args.get('name')}**"
    if name == "set_channel_lock":
        state = "قفل" if args.get("locked") else "فتح"
        return f"• **{state}** الروم الكتابي: **{args.get('channel_name')}**"
    if name == "create_role":
        return f"• إنشاء رتبة جديدة باسم: **{args.get('name')}**"
    if name == "edit_role":
        return f"• تعديل الرتبة: **{args.get('current_name')}**"
    if name == "delete_role":
        return f"• **حذف** الرتبة: **{args.get('name')}**"
    if name == "assign_role":
        return f"• منح رتبة **{args.get('role_name')}** للعضو **{args.get('member_query')}**"
    if name == "remove_role":
        return f"• سحب رتبة **{args.get('role_name')}** من العضو **{args.get('member_query')}**"
    if name == "send_announcement":
        return f"• إرسال رسالة إدارية في روم **{args.get('channel_name')}**"
    if name == "purge_messages":
        return f"• **حذف** آخر **{args.get('limit')}** رسالة في روم **{args.get('channel_name')}**"
    if name == "timeout_member":
        mins = int(args.get("minutes", 0))
        if mins <= 0:
            return f"• إلغاء التايم آوت عن العضو **{args.get('member_query')}**"
        return f"• إعطاء تايم آوت للعضو **{args.get('member_query')}** لمدة **{mins}** دقيقة"
    if name == "kick_or_ban_member":
        act = "حظر (Ban)" if args.get("action") == "ban" else "طرد (Kick)"
        return f"• **{act}** للعضو: **{args.get('member_query')}**"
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

    if name == "delete_category":
        cat_name = str(args.get("name", "")).strip()
        del_chs = bool(args.get("delete_channels", False))
        cat = discord.utils.get(guild.categories, name=cat_name)
        if not cat:
            return f"لم يتم العثور على القسم **{cat_name}**."
        if del_chs:
            for ch in list(cat.channels):
                await ch.delete()
        await cat.delete()
        return f"تم حذف القسم: **{cat_name}**"

    if name == "create_channel":
        ch_name = str(args.get("name", "")).strip()
        ch_type = args.get("channel_type", "text")
        cat_name = str(args.get("category_name", "")).strip()
        topic = str(args.get("topic", "")).strip() or None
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
        ch = await guild.create_text_channel(name=ch_name, category=parent, topic=topic)
        return f"تم إنشاء الروم الكتابي: **{ch.name}**"

    if name == "edit_channel":
        cur_name = str(args.get("current_name", "")).strip()
        ch = discord.utils.get(guild.channels, name=cur_name)
        if not ch:
            return f"لم يتم العثور على الروم **{cur_name}**."
        kwargs = {}
        if args.get("new_name"):
            kwargs["name"] = str(args["new_name"]).strip()
        if isinstance(ch, discord.TextChannel):
            if "topic" in args and args["topic"] is not None:
                kwargs["topic"] = str(args["topic"]).strip()
            if "slowmode_delay" in args and args["slowmode_delay"] is not None:
                kwargs["slowmode_delay"] = max(0, min(21600, int(args["slowmode_delay"])))
        if isinstance(ch, discord.VoiceChannel) and "user_limit" in args and args["user_limit"] is not None:
            kwargs["user_limit"] = max(0, min(99, int(args["user_limit"])))
        if not kwargs:
            return f"لم يتم تحديد تعديلات صالحة للروم **{cur_name}**."
        await ch.edit(**kwargs)
        return f"تم تحديث إعدادات الروم: **{ch.name}**"

    if name == "move_channel":
        ch_name = str(args.get("channel_name", "")).strip()
        target_cat_name = str(args.get("target_category", "")).strip()
        ch = discord.utils.get(guild.channels, name=ch_name)
        if not ch or isinstance(ch, discord.CategoryChannel):
            return f"لم يتم العثور على الروم **{ch_name}**."
        if target_cat_name.lower() in ("none", "بدون", "لا يوجد"):
            await ch.edit(category=None)
            return f"تم إخراج الروم **{ch.name}** من الأقسام."
        cat = discord.utils.get(guild.categories, name=target_cat_name)
        if not cat:
            cat = await guild.create_category(name=target_cat_name)
        await ch.edit(category=cat)
        return f"تم نقل الروم **{ch.name}** إلى قسم **{cat.name}**"

    if name == "delete_channel":
        ch_name = str(args.get("name", "")).strip()
        ch = discord.utils.get(guild.channels, name=ch_name)
        if not ch:
            return f"لم يتم العثور على الروم **{ch_name}**."
        await ch.delete()
        return f"تم حذف الروم: **{ch_name}**"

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

    if name == "create_role":
        role_name = str(args.get("name", "")).strip()
        if not role_name:
            return "تعذّر إنشاء الرتبة: الاسم فارغ."
        color = parse_hex_color(args.get("hex_color")) or discord.Color.default()
        hoist = bool(args.get("hoist", False))
        mentionable = bool(args.get("mentionable", False))
        role = await guild.create_role(name=role_name, color=color, hoist=hoist, mentionable=mentionable)
        return f"تم إنشاء الرتبة: **{role.name}**"

    if name == "edit_role":
        cur_name = str(args.get("current_name", "")).strip()
        role = discord.utils.get(guild.roles, name=cur_name)
        if not role or role.is_default():
            return f"لم يتم العثور على الرتبة **{cur_name}**."
        kwargs = {}
        if args.get("new_name"):
            kwargs["name"] = str(args["new_name"]).strip()
        parsed_col = parse_hex_color(args.get("hex_color"))
        if parsed_col:
            kwargs["color"] = parsed_col
        if "hoist" in args and args["hoist"] is not None:
            kwargs["hoist"] = bool(args["hoist"])
        if "mentionable" in args and args["mentionable"] is not None:
            kwargs["mentionable"] = bool(args["mentionable"])
        if not kwargs:
            return f"لم يتم تحديد تعديلات للرتبة **{cur_name}**."
        await role.edit(**kwargs)
        return f"تم تعديل الرتبة: **{role.name}**"

    if name == "delete_role":
        role_name = str(args.get("name", "")).strip()
        role = discord.utils.get(guild.roles, name=role_name)
        if not role or role.is_default():
            return f"لم يتم العثور على الرتبة **{role_name}**."
        await role.delete()
        return f"تم حذف الرتبة: **{role_name}**"

    if name == "assign_role":
        member = find_member(guild, str(args.get("member_query", "")))
        role_name = str(args.get("role_name", "")).strip()
        role = discord.utils.get(guild.roles, name=role_name)
        if not member:
            return f"لم يتم العثور على العضو **{args.get('member_query')}**."
        if not role or role.is_default():
            return f"لم يتم العثور على الرتبة **{role_name}**."
        await member.add_roles(role)
        return f"تم منح رتبة **{role.name}** للعضو **{member.display_name}**"

    if name == "remove_role":
        member = find_member(guild, str(args.get("member_query", "")))
        role_name = str(args.get("role_name", "")).strip()
        role = discord.utils.get(guild.roles, name=role_name)
        if not member:
            return f"لم يتم العثور على العضو **{args.get('member_query')}**."
        if not role or role.is_default():
            return f"لم يتم العثور على الرتبة **{role_name}**."
        await member.remove_roles(role)
        return f"تم سحب رتبة **{role.name}** من العضو **{member.display_name}**"

    if name == "send_announcement":
        ch_name = str(args.get("channel_name", "")).strip()
        text = str(args.get("message", "")).strip()
        ch = discord.utils.get(guild.text_channels, name=ch_name)
        if not ch or not text:
            return f"تعذّر إرسال الرسالة إلى **{ch_name}**."
        await ch.send(text[:1950])
        return f"تم إرسال الرسالة إلى روم **{ch.name}**"

    if name == "purge_messages":
        ch_name = str(args.get("channel_name", "")).strip()
        limit = max(1, min(100, int(args.get("limit", 10))))
        ch = discord.utils.get(guild.text_channels, name=ch_name)
        if not ch:
            return f"لم يتم العثور على الروم الكتابي **{ch_name}**."
        deleted = await ch.purge(limit=limit)
        return f"تم حذف **{len(deleted)}** رسالة من روم **{ch.name}**"

    if name == "timeout_member":
        member = find_member(guild, str(args.get("member_query", "")))
        minutes = int(args.get("minutes", 0))
        reason = str(args.get("reason", "إجراء إداري")).strip()
        if not member:
            return f"لم يتم العثور على العضو **{args.get('member_query')}**."
        if minutes <= 0:
            await member.timeout(None, reason=reason)
            return f"تم رفع التايم آوت عن **{member.display_name}**"
        duration = datetime.timedelta(minutes=min(40320, minutes))
        await member.timeout(duration, reason=reason)
        return f"تم إعطاء تايم آوت للعضو **{member.display_name}** لمدة **{minutes}** دقيقة"

    if name == "kick_or_ban_member":
        member = find_member(guild, str(args.get("member_query", "")))
        action = args.get("action", "kick")
        reason = str(args.get("reason", "إجراء إداري")).strip()
        if not member:
            return f"لم يتم العثور على العضو **{args.get('member_query')}**."
        if action == "ban":
            await member.ban(reason=reason)
            return f"تم حظر العضو **{member.display_name}** من السيرفر"
        await member.kick(reason=reason)
        return f"تم طرد العضو **{member.display_name}** من السيرفر"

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
                results.append(f"• لا أملك صلاحية كافية لتنفيذ: `{call['name']}` (تأكد أن رتبتي أعلى)")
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
                text_out, calls = await asyncio.wait_for(analyze_or_plan(msg.guild, prompt), timeout=18)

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
