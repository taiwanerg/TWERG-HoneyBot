import discord
from settings.settings_utils import load_guild_settings, save_guild_settings

class LogSettingsView(discord.ui.View):
    def __init__(self, bot, guild_id: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.guild_id_str = str(guild_id)
        self.message = None

        self.hp_settings = load_guild_settings(self.guild_id)
        self._build_components()

    def _build_components(self):
        self.clear_items()

        # 1. 防護日誌頻道選單 (Row 0)
        self.log_channel_select = discord.ui.ChannelSelect(
            placeholder="選擇本伺服器防護日誌紀錄頻道 (可選, 清除則停用)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            row=0
        )
        self.log_channel_select.callback = self.log_channel_callback
        self.add_item(self.log_channel_select)

        # 2. 紅燈風險通報標記身分組選單 (Row 1)
        self.alert_role_select = discord.ui.RoleSelect(
            placeholder="選擇紅燈新成員通報要標記的身分組 (可選, 清除則不標記)",
            min_values=0,
            max_values=1,
            row=1
        )
        self.alert_role_select.callback = self.alert_role_callback
        self.add_item(self.alert_role_select)

        # 3. 返回按鈕 (Row 2)
        self.back_btn = discord.ui.Button(
            label="返回主設定",
            style=discord.ButtonStyle.secondary,
            emoji="↩️",
            row=2
        )
        self.back_btn.callback = self.back_callback
        self.add_item(self.back_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ 只有伺服器管理員才能操作防護日誌設定！", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                for item in self.children:
                    item.disabled = True
                await self.message.edit(view=self)
            except Exception:
                pass

    def build_embed(self, guild: discord.Guild) -> discord.Embed:
        embed = discord.Embed(
            title="`📡` 本伺服器獨立防護日誌設定",
            description="指定一個文字頻道作為本伺服器的防護事件紀錄日誌，不會收到機器人其他伺服器的無關 Console 底層調試訊息。",
            color=0x41809b
        )

        log_ch_id = self.hp_settings.get("log_channel_id")
        log_ch = guild.get_channel(int(log_ch_id)) if log_ch_id else None
        log_str = f"🟢 {log_ch.mention}" if log_ch else "`🔴` 未設定 (僅記錄於中央主日誌)"

        embed.add_field(name="目前防護日誌頻道", value=log_str, inline=False)

        role_id = self.hp_settings.get("risk_alert_role_id")
        role = guild.get_role(int(role_id)) if role_id else None
        role_str = f"🟢 {role.mention}" if role else "`🔴` 未設定 (紅燈通報不標記任何人)"
        embed.add_field(name="紅燈新成員通報標記身分組", value=role_str, inline=False)
        embed.add_field(
            name="📋 包含的紀錄事件類型",
            value=(
                "• 🚨 **蜜罐自動 BAN** (蜜罐頻道發言處決)\n"
                "• 🚨 **陷阱身份組自動 BAN** (提及陷阱身份組處決)\n"
                "• 🚨 **惡意帳號自動處決** (3 天禁言通報)\n"
                "• 🔨 **管理員按鈕處決** (管理員處決與黑名單自動加入紀錄)\n"
                "• 🤝 **跨伺服器聯防同步 BAN** (源自其他伺服器的聯防預先封鎖紀錄)\n"
                "• 🟡🔴 **新成員風險通報** (紅燈會標記上方指定的身分組)"
            ),
            inline=False
        )
        embed.set_footer(text="點擊下方選單指定本伺服器的文字頻道與通報身分組")

        return embed

    async def log_channel_callback(self, interaction: discord.Interaction):
        if self.log_channel_select.values:
            cid = self.log_channel_select.values[0].id
            self.hp_settings["log_channel_id"] = cid
        else:
            self.hp_settings["log_channel_id"] = None

        save_guild_settings(self.guild_id, self.hp_settings)

        self._build_components()
        await interaction.response.edit_message(embed=self.build_embed(interaction.guild), view=self)

    async def alert_role_callback(self, interaction: discord.Interaction):
        if self.alert_role_select.values:
            self.hp_settings["risk_alert_role_id"] = self.alert_role_select.values[0].id
        else:
            self.hp_settings["risk_alert_role_id"] = None

        save_guild_settings(self.guild_id, self.hp_settings)

        self._build_components()
        await interaction.response.edit_message(embed=self.build_embed(interaction.guild), view=self)

    async def back_callback(self, interaction: discord.Interaction):
        from settings.settings_main import SettingsView
        main_view = SettingsView(self.bot, self.guild_id)
        main_view.message = self.message
        content, embed = main_view.get_content_and_embed(interaction.guild)
        await interaction.response.edit_message(content=content, embed=embed, view=main_view)
