import asyncio
import datetime
import re
import discord

from cogs.server_check import is_server_authorized
from settings.settings_utils import load_guild_settings, get_custom_bad_words, get_custom_regex_patterns
from ryker_keywords import NICKNAME_EXCLUDED_WORDS
from defense_modules.defense_bad_words import text_without_emojis, normalize_text
from defense_modules.defense_automod_quarantine import (
    TIMEOUT_DURATION, is_automod_quarantined, handle_quarantined_member, is_immune,
    member_profile_lines, send_join_report,
)

# ----------------------------------------------------
# 可調參數
# ----------------------------------------------------
# 系統歡迎訊息到達時 AutoMod 標記可能尚未套用，依序等待後重新抓取成員資料
JOIN_FETCH_DELAYS = (3, 10)

NEW_ACCOUNT_AGE = datetime.timedelta(days=7)    # 「新帳號」定義
BRAND_NEW_ACCOUNT_AGE = datetime.timedelta(days=1)

# 風險通報卡配分 (分數僅內部使用，不顯示於卡片)
SCORE_NAME_BAD_WORD = 3      # 名稱命中敏感詞庫/正則
SCORE_NAME_FK_BTCH = 2       # 名稱含 fk 或 btch 字樣
SCORE_DEFAULT_AVATAR = 1
SCORE_BRAND_NEW_ACCOUNT = 2  # 未滿 1 天
SCORE_NEW_ACCOUNT = 1        # 1–7 天
YELLOW_MIN_SCORE = 3
RED_MIN_SCORE = 5            # 且必須至少命中一項名稱項目

# 高風險新用戶 (預設頭像 + 新帳號) 加嚴監控
STRICT_THRESHOLD_MULTIPLIER = 2   # 畢業門檻倍數
STRICT_FLOOD_MAX_MESSAGES = 2     # 5 秒內超過此則數即判定洗板 (一般為 3)
STRICT_INVITE_MAX_COUNT = 3       # 前幾則發言內含邀請連結即處置

FK_PATTERN = re.compile(r'f+u*c*k+', re.IGNORECASE)
BTCH_PATTERN = re.compile(r'b+[i1!]?t+c+h', re.IGNORECASE)
INVITE_PATTERN = re.compile(r'(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]+', re.IGNORECASE)

_EXCLUDED_NAME_WORDS = {w.lower() for w in NICKNAME_EXCLUDED_WORDS}

LEVEL_GREEN, LEVEL_YELLOW, LEVEL_RED = "green", "yellow", "red"


# ----------------------------------------------------
# 個人資料判斷
# ----------------------------------------------------
def uses_default_avatar(user) -> bool:
    return user.avatar is None and getattr(user, "guild_avatar", None) is None


def account_age(user, now: datetime.datetime = None) -> datetime.timedelta:
    return (now or discord.utils.utcnow()) - user.created_at


def is_high_risk_profile(user, now: datetime.datetime = None) -> bool:
    """高風險新用戶：使用官方預設頭像，且帳號建立未滿 7 天"""
    return uses_default_avatar(user) and account_age(user, now) < NEW_ACCOUNT_AGE


def _profile_names(member) -> list[tuple[str, str]]:
    names = [
        ("帳號名稱", member.name),
        ("顯示名稱", getattr(member, "global_name", None)),
        ("伺服器暱稱", getattr(member, "nick", None)),
    ]
    return [(label, text) for label, text in names if text]


def find_name_violation(guild_id: int, member) -> str | None:
    """
    以 DB 敏感詞庫與正則比對成員名稱，回傳命中說明；未命中回傳 None。
    NICKNAME_EXCLUDED_WORDS 內的通用短詞在名稱中不算命中，避免誤判。
    """
    words = [w for w in get_custom_bad_words(str(guild_id)) if w.lower() not in _EXCLUDED_NAME_WORDS]
    patterns = get_custom_regex_patterns(str(guild_id))

    for label, text in _profile_names(member):
        match_text = text_without_emojis(text)
        norm_text = normalize_text(match_text)
        for word in words:
            if word in match_text or word in norm_text:
                return f"{label}含敏感詞「{word}」"
        for pattern in patterns:
            for target in (match_text, norm_text):
                try:
                    matched = re.search(pattern, target)
                except re.error:
                    break
                if matched and matched.group(0).lower() not in _EXCLUDED_NAME_WORDS:
                    return f"{label}符合敏感詞正則「{matched.group(0)}」"
    return None


def assess_join_risk(member, guild_id: int, bad_users: set[int], now: datetime.datetime = None):
    """
    評估新成員風險，回傳 (燈號, 命中項目清單, 名稱敏感詞命中說明)。
    紅燈：黑名單，或總分 >= 5 且至少命中一項名稱項目；黃燈：總分 >= 3；其餘為綠燈。
    """
    items = []
    score = 0
    has_name_item = False

    in_bad_users = member.id in bad_users
    if in_bad_users:
        items.append("ID 在惡意帳號黑名單 (bad_users)")

    violation = find_name_violation(guild_id, member)
    if violation:
        items.append(violation)
        score += SCORE_NAME_BAD_WORD
        has_name_item = True

    latin_names = [text for label, text in _profile_names(member) if label != "伺服器暱稱"]
    has_fk = any(FK_PATTERN.search(text) for text in latin_names)
    has_btch = any(BTCH_PATTERN.search(text) for text in latin_names)
    if has_fk:
        items.append("名稱含 fk 字樣")
    if has_btch:
        items.append("名稱含 btch 字樣")
    if has_fk or has_btch:
        score += SCORE_NAME_FK_BTCH
        has_name_item = True

    if uses_default_avatar(member):
        items.append("使用官方預設頭像")
        score += SCORE_DEFAULT_AVATAR

    age = account_age(member, now)
    if age < BRAND_NEW_ACCOUNT_AGE:
        items.append("帳號建立未滿 1 天")
        score += SCORE_BRAND_NEW_ACCOUNT
    elif age < NEW_ACCOUNT_AGE:
        items.append("帳號建立未滿 7 天")
        score += SCORE_NEW_ACCOUNT

    if in_bad_users or (score >= RED_MIN_SCORE and has_name_item):
        level = LEVEL_RED
    elif score >= YELLOW_MIN_SCORE:
        level = LEVEL_YELLOW
    else:
        level = LEVEL_GREEN
    return level, items, violation


# ----------------------------------------------------
# 加入流程 (系統歡迎訊息觸發，不需 Server Members Intent)
# ----------------------------------------------------
def is_join_message(message: discord.Message) -> bool:
    return message.guild is not None and message.type == discord.MessageType.new_member


async def process_join_message(cog, message: discord.Message):
    """
    1. AutoMod 名稱隔離連動：有隔離標記即禁言 3 天 (defense_automod_quarantine)
    2. 名稱命中敏感詞 + 預設頭像 + 新帳號：直接禁言 3 天
    3. 其餘依風險分級發送黃燈/紅燈通報卡，綠燈不發卡
    """
    guild = message.guild
    if message.author.bot or not is_server_authorized(guild.id):
        return
    settings = load_guild_settings(guild.id)
    quarantine_on = settings.get("automod_quarantine_enabled", True)
    risk_on = settings.get("join_risk_enabled", True)
    if not (quarantine_on or risk_on):
        return

    # 未啟用 AutoMod 連動時不需等待標記，抓取一次即可
    delays = JOIN_FETCH_DELAYS if quarantine_on else JOIN_FETCH_DELAYS[:1]
    member = None
    for delay in delays:
        await asyncio.sleep(delay)
        try:
            member = await guild.fetch_member(message.author.id)
        except discord.NotFound:
            return  # 已離開伺服器
        except discord.HTTPException as e:
            print(f"⚠️ [新成員檢查] 取得成員 {message.author.id} 資料失敗: {e}")
            continue
        if quarantine_on and is_automod_quarantined(member):
            await handle_quarantined_member(cog, member)
            return

    if member is not None and risk_on:
        await evaluate_new_member(cog, member, settings)


async def evaluate_new_member(cog, member: discord.Member, settings: dict):
    guild = member.guild
    if member.bot or is_immune(member, settings.get("excluded_roles", [])):
        return
    if cog.is_user_archived(guild.id, member.id) or member.is_timed_out():
        return

    level, items, violation = assess_join_risk(member, guild.id, cog.get_bad_users())

    if violation and is_high_risk_profile(member):
        if await _timeout_for_name_violation(cog, member, violation):
            return

    if level == LEVEL_GREEN:
        print(f"ℹ️ [新成員檢查] {member} ({member.id}) 為綠燈，不發送通報")
        return
    await _send_risk_card(cog, member, level, items, settings)


async def _timeout_for_name_violation(cog, member: discord.Member, violation: str) -> bool:
    me = member.guild.me
    if me is None or not me.guild_permissions.moderate_members or member.top_role >= me.top_role:
        print(f"⚠️ [新成員檢查] 無法禁言 {member} ({member.id})：機器人權限或身分組順位不足")
        return False
    try:
        await member.timeout(TIMEOUT_DURATION, reason=f"新帳號且使用預設頭像，{violation}")
    except discord.HTTPException as e:
        print(f"⚠️ [新成員檢查] 禁言 {member} ({member.id}) 失敗: {e}")
        return False

    print(f"🚨 [新成員檢查] 已禁言 3 天名稱違規新帳號 {member} ({member.id}) - {violation}")
    embed = discord.Embed(
        description=(
            f"已匹配到惡意用戶 {member.mention} (`{member.name}`)\n"
            f"已執行 **3 天禁言** 處置，等待管理員進行後續處決操作。\n\n"
            f"**原因**：新帳號且使用預設頭像，{violation}。\n"
            f"{member_profile_lines(member)}"
            f"請管理員檢查用戶紀錄，以免誤 BAN。"
        ),
        color=discord.Color.red()
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text="TWERG HoneyBot 防護系統")
    await send_join_report(cog, member, embed, "🚨 用戶已自動禁言 3 天（等待管理員處理）")
    return True


def build_risk_embed(member: discord.Member, level: str, items: list[str]) -> discord.Embed:
    is_red = level == LEVEL_RED
    embed = discord.Embed(
        title="🔴 高風險新成員" if is_red else "🟡 需注意新成員",
        description=(
            f"{member.mention} (`{member.name}`)\n"
            f"{member_profile_lines(member)}\n"
            f"**命中項目**\n" + "\n".join(f"• {item}" for item in items)
        ),
        color=discord.Color.red() if is_red else discord.Color.gold()
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text="TWERG HoneyBot 防護系統 · 新成員風險通報")
    return embed


async def _send_risk_card(cog, member: discord.Member, level: str, items: list[str], settings: dict):
    embed = build_risk_embed(member, level, items)
    content = "🔴 高風險新成員加入" if level == LEVEL_RED else "🟡 需注意新成員加入"
    log_content = content
    allowed_mentions = None

    role_id = settings.get("risk_alert_role_id")
    role = member.guild.get_role(int(role_id)) if (level == LEVEL_RED and role_id) else None
    if role is not None:
        log_content = f"{role.mention} {content}"
        allowed_mentions = discord.AllowedMentions(everyone=False, users=False, roles=[role])

    await send_join_report(cog, member, embed, content, log_content=log_content, allowed_mentions=allowed_mentions)


# ----------------------------------------------------
# 高風險新用戶加嚴監控：邀請連結
# ----------------------------------------------------
async def check_invite_link(cog, message: discord.Message, current_count: int) -> bool:
    """
    高風險新用戶 (預設頭像 + 新帳號) 前 3 則發言內含 Discord 邀請連結：刪除訊息並禁言 3 天。
    回傳 True 表示已有處置，跳過後續檢查。
    """
    if current_count > STRICT_INVITE_MAX_COUNT or not INVITE_PATTERN.search(message.content or ""):
        return False

    try:
        await message.delete()
    except Exception:
        pass
    me = message.guild.me
    if me is not None and me.guild_permissions.moderate_members and me.top_role > message.author.top_role:
        try:
            reason = "高風險新帳號 (預設頭像 + 新帳號) 發送 Discord 邀請連結"
            await message.author.timeout(TIMEOUT_DURATION, reason=reason)
            await cog._send_kill_announcement(message.channel, message.author, reason, raw_content=message.content)
            print(f"🚨 [邀請連結模組] 已禁言 3 天高風險新帳號 {message.author} ({message.author.id})")
        except Exception as e:
            print(f"⚠️ [邀請連結模組] 處決用戶失敗: {e}")
    return True
