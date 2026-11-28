import datetime
import json
import os
import discord

from cogs.server_check import is_server_authorized
from settings.settings_utils import load_guild_settings, send_server_log

TIMEOUT_DURATION = datetime.timedelta(days=3)
TIMEOUT_REASON = "AutoMod 名稱隔離 (AUTOMOD_QUARANTINED_USERNAME)，自動禁言 3 天待管理員確認"

# 同一成員的 join / update 事件可能幾乎同時抵達，避免重複處置與重複通報
_in_progress: set[tuple[int, int]] = set()


# Discord GuildMemberFlags: AUTOMOD_QUARANTINED_USERNAME = 1 << 7
# 直接讀取原始 bit，舊版 discord.py (< 2.4) 的 MemberFlags 沒有此屬性
AUTOMOD_QUARANTINED_USERNAME_FLAG = 1 << 7


def is_automod_quarantined(member: discord.Member) -> bool:
    return bool(member.flags.value & AUTOMOD_QUARANTINED_USERNAME_FLAG)


def became_quarantined(before: discord.Member, after: discord.Member) -> bool:
    """只在標記由無變有時觸發，避免其他成員資料更新重複處置"""
    return is_automod_quarantined(after) and not is_automod_quarantined(before)


def is_immune(member: discord.Member, excluded_roles: list[int]) -> bool:
    me = member.guild.me
    return (
        member.guild_permissions.administrator
        or any(role.id in excluded_roles for role in member.roles)
        or (me is not None and member.top_role >= me.top_role)
    )


async def handle_quarantined_member(cog, member: discord.Member) -> bool:
    """
    AutoMod 名稱隔離連動防護
    AutoMod 為第一道防線（隔離、無法發言）；本模組偵測到 automod_quarantined_username 標記後，
    直接執行 3 天禁言並通報管理頻道，避免對方改名後自動解除隔離回來。
    回傳 True 表示已執行禁言。
    """
    guild = member.guild
    if member.bot or not is_automod_quarantined(member):
        return False
    if not is_server_authorized(guild.id):
        return False

    key = (guild.id, member.id)
    if key in _in_progress:
        return False
    _in_progress.add(key)
    try:
        settings = load_guild_settings(guild.id)
        if not settings.get("automod_quarantine_enabled", True):
            return False
        if is_immune(member, settings.get("excluded_roles", [])):
            return False
        # 已在本伺服器歸檔畢業的老成員不處置，交由 AutoMod 隔離與管理員判斷
        if cog.is_user_archived(guild.id, member.id):
            print(f"ℹ️ [AutoMod隔離模組] {member} ({member.id}) 為已畢業老成員，略過自動禁言")
            return False
        if member.is_timed_out():
            return False

        me = guild.me
        if me is None or not me.guild_permissions.moderate_members:
            print(f"⚠️ [AutoMod隔離模組] 機器人在 {guild.name} 缺少禁言成員權限，無法處置 {member} ({member.id})")
            return False

        try:
            await member.timeout(TIMEOUT_DURATION, reason=TIMEOUT_REASON)
        except discord.HTTPException as e:
            print(f"⚠️ [AutoMod隔離模組] 禁言 {member} ({member.id}) 失敗: {e}")
            return False

        print(f"🚨 [AutoMod隔離模組] 已禁言 3 天 AutoMod 名稱隔離用戶 {member} ({member.id})")
        await _send_quarantine_announcement(cog, member)
        return True
    finally:
        _in_progress.discard(key)


def member_profile_lines(member: discord.Member) -> str:
    """通報卡共用的成員資料欄位 (顯示名稱、帳號建立時間、頭像狀態)"""
    created = discord.utils.format_dt(member.created_at, "R")
    has_default_avatar = member.avatar is None and getattr(member, "guild_avatar", None) is None
    return (
        f"**顯示名稱**：`{getattr(member, 'global_name', None) or '（無）'}`\n"
        f"**帳號建立**：{created}\n"
        f"**頭像**：{'官方預設頭像' if has_default_avatar else '自訂頭像'}\n"
    )


async def send_join_report(cog, member: discord.Member, embed: discord.Embed, content: str,
                           log_content: str = None, allowed_mentions: discord.AllowedMentions = None):
    """
    將加入相關通報發至伺服器日誌頻道 (log_channel_id) 與 CONSOLE 頻道，附管理員快捷處置按鈕。
    log_content 可帶身分組標記，僅用於伺服器日誌頻道；CONSOLE 一律使用不含標記的 content。
    """
    from cogs.defense import RykerAdminActionView

    settings = load_guild_settings(member.guild.id)
    log_ch_id = settings.get("log_channel_id")
    if log_ch_id:
        await send_server_log(
            member.guild, embed, view=RykerAdminActionView(member),
            content=log_content or content,
            allowed_mentions=allowed_mentions or discord.AllowedMentions.none()
        )
    else:
        print(f"⚠️ [新成員通報] {member.guild.name} 未設定日誌頻道，僅通報 CONSOLE")

    try:
        if os.path.exists('config.json'):
            with open('config.json', 'r', encoding='utf-8') as f:
                console_id = json.load(f).get("CONSOLE_ID")
            if console_id:
                console_channel = cog.bot.get_channel(int(console_id))
                if console_channel and str(console_channel.id) != str(log_ch_id):
                    await console_channel.send(
                        content=content, embed=embed, view=RykerAdminActionView(member),
                        allowed_mentions=discord.AllowedMentions.none()
                    )
    except Exception as e:
        print(f"⚠️ [新成員通報] 無法在 CONSOLE 頻道發送通報: {e}")


async def _send_quarantine_announcement(cog, member: discord.Member):
    embed = discord.Embed(
        description=(
            f"AutoMod 已隔離名稱違規成員 {member.mention} (`{member.name}`)\n"
            f"已執行 **3 天禁言** 處置，等待管理員進行後續處決操作。\n\n"
            f"**原因**：成員名稱觸發 AutoMod 規則（AUTOMOD_QUARANTINED_USERNAME）。\n"
            f"{member_profile_lines(member)}"
            f"請管理員檢查用戶紀錄，以免誤 BAN。"
        ),
        color=discord.Color.red()
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text="TWERG HoneyBot 防護系統")
    await send_join_report(cog, member, embed, "🚨 AutoMod 隔離用戶已自動禁言 3 天（等待管理員處理）")
