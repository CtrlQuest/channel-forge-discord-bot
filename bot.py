import os
import re
import time
import asyncio
import discord
from discord import app_commands
from discord.ext import commands
import aiosqlite
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
WHITELIST_ROLE_ID = int(os.getenv("WHITELIST_ROLE_ID", "0"))
GROUPS_CATEGORY_ID = int(os.getenv("GROUPS_CATEGORY_ID", "0"))
BOT_LOG_CHANNEL_ID = int(os.getenv("BOT_LOG_CHANNEL_ID", "0"))
USE_GROUP_ROLES = os.getenv("USE_GROUP_ROLES", "true").lower() == "true"

DB_PATH = "groups.db"

# Auto-delete settings
AUTO_DELETE_DAYS = 7
CLEANUP_INTERVAL_SECONDS = 6 * 60 * 60  # every 6 hours

# Cooldown settings (per user)
CREATE_COOLDOWN_SECONDS = 24 * 60 * 60  # 24 hours


intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.messages = True  # needed for on_message timestamps (no message content intent required)
# intents.message_content remains False (default) - we don't need message content

bot = commands.Bot(command_prefix="!", intents=intents)


def now_ts() -> int:
    return int(time.time())


def sanitize_channel_name(name: str) -> str:
    name = name.strip().lower()
    name = re.sub(r"[^a-z0-9 _-]+", "", name)
    name = re.sub(r"\s+", "-", name)
    name = re.sub(r"-{2,}", "-", name)
    return name[:80] if name else "group"


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    return f"{hours}h {minutes}m"


async def log(guild: discord.Guild, message: str):
    if BOT_LOG_CHANNEL_ID:
        ch = guild.get_channel(BOT_LOG_CHANNEL_ID)
        if isinstance(ch, discord.TextChannel):
            await ch.send(message)


def has_whitelist(member: discord.Member) -> bool:
    return any(r.id == WHITELIST_ROLE_ID for r in member.roles)


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS groups (
                owner_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL UNIQUE,
                voice_channel_id INTEGER,
                role_id INTEGER,
                webhook_id INTEGER,
                webhook_token TEXT,
                locked INTEGER DEFAULT 0,
                last_active INTEGER DEFAULT 0,
                PRIMARY KEY (guild_id, owner_id)
            );
            """
        )

        # Cooldowns table (persists create cooldown across restarts)
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS cooldowns (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                last_create INTEGER NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );
            """
        )

        # Lightweight migration for older DBs (if you already had a table)
        async with db.execute("PRAGMA table_info(groups);") as cur:
            cols = {row[1] for row in await cur.fetchall()}

        async def add_col(sql: str):
            try:
                await db.execute(sql)
            except Exception:
                pass

        if "voice_channel_id" not in cols:
            await add_col("ALTER TABLE groups ADD COLUMN voice_channel_id INTEGER;")
        if "locked" not in cols:
            await add_col("ALTER TABLE groups ADD COLUMN locked INTEGER DEFAULT 0;")
        if "last_active" not in cols:
            await add_col("ALTER TABLE groups ADD COLUMN last_active INTEGER DEFAULT 0;")

        await db.execute("CREATE INDEX IF NOT EXISTS idx_groups_owner ON groups(owner_id);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_groups_channel ON groups(channel_id);")
        await db.commit()


async def get_group_by_owner(guild_id: int, owner_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT channel_id, voice_channel_id, role_id, webhook_id, webhook_token, locked, last_active
            FROM groups WHERE guild_id=? AND owner_id=?
            """,
            (guild_id, owner_id),
        ) as cur:
            return await cur.fetchone()


async def get_group_by_channel(guild_id: int, channel_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT owner_id, channel_id, voice_channel_id, role_id, webhook_id, webhook_token, locked, last_active
            FROM groups WHERE guild_id=? AND channel_id=?
            """,
            (guild_id, channel_id),
        ) as cur:
            return await cur.fetchone()


async def get_group_by_owner_only(guild_id: int, owner_id: int):
    # Used for owner-leave cleanup
    return await get_group_by_owner(guild_id, owner_id)


async def set_last_active_by_owner(guild_id: int, owner_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE groups SET last_active=? WHERE guild_id=? AND owner_id=?",
            (now_ts(), guild_id, owner_id),
        )
        await db.commit()


async def set_last_active_by_channel(guild_id: int, channel_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE groups SET last_active=? WHERE guild_id=? AND channel_id=?",
            (now_ts(), guild_id, channel_id),
        )
        await db.commit()


async def set_locked(guild_id: int, owner_id: int, locked: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE groups SET locked=? WHERE guild_id=? AND owner_id=?",
            (1 if locked else 0, guild_id, owner_id),
        )
        await db.commit()


async def update_owner(guild_id: int, old_owner: int, new_owner: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE groups SET owner_id=? WHERE guild_id=? AND owner_id=?",
            (new_owner, guild_id, old_owner),
        )
        await db.commit()


async def delete_group_record(guild_id: int, owner_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM groups WHERE guild_id=? AND owner_id=?", (guild_id, owner_id))
        await db.commit()


async def save_group_record(
    guild_id: int,
    owner_id: int,
    channel_id: int,
    voice_channel_id: int | None,
    role_id: int | None,
    webhook: discord.Webhook,
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT OR REPLACE INTO groups
              (owner_id, guild_id, channel_id, voice_channel_id, role_id, webhook_id, webhook_token, locked, last_active)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (owner_id, guild_id, channel_id, voice_channel_id, role_id, webhook.id, webhook.token, now_ts()),
        )
        await db.commit()


async def update_webhook(guild_id: int, owner_id: int, webhook: discord.Webhook):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE groups SET webhook_id=?, webhook_token=?, last_active=? WHERE guild_id=? AND owner_id=?",
            (webhook.id, webhook.token, now_ts(), guild_id, owner_id),
        )
        await db.commit()


# --- COOLDOWN HELPERS (persisted) ---
async def get_last_create(guild_id: int, user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT last_create FROM cooldowns WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else 0


async def set_last_create(guild_id: int, user_id: int, ts: int):
    # Uses SQLite UPSERT. If your SQLite is very old and errors here,
    # replace this with INSERT OR REPLACE and include all columns.
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO cooldowns (guild_id, user_id, last_create)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET last_create=excluded.last_create
            """,
            (guild_id, user_id, ts),
        )
        await db.commit()


async def cleanup_group_resources(
    guild: discord.Guild,
    owner_id: int,
    channel_id: int | None,
    voice_channel_id: int | None,
    role_id: int | None,
    webhook_id: int | None,
    webhook_token: str | None,
    reason: str,
):
    # Delete webhook
    if webhook_id and webhook_token:
        try:
            wh = discord.Webhook.from_url(
                f"https://discord.com/api/webhooks/{webhook_id}/{webhook_token}",
                client=bot,
            )
            await wh.delete(reason=reason)
        except Exception:
            pass

    # Delete role
    if role_id and USE_GROUP_ROLES:
        role = guild.get_role(role_id)
        if role:
            try:
                await role.delete(reason=reason)
            except Exception:
                pass

    # Delete DB record first
    await delete_group_record(guild.id, owner_id)

    # Delete channels
    ch = guild.get_channel(channel_id) if channel_id else None
    if isinstance(ch, discord.TextChannel):
        try:
            await ch.delete(reason=reason)
        except Exception:
            pass

    vc = guild.get_channel(voice_channel_id) if voice_channel_id else None
    if isinstance(vc, discord.VoiceChannel):
        try:
            await vc.delete(reason=reason)
        except Exception:
            pass


class Group(commands.Cog):
    def __init__(self, bot_: commands.Bot):
        self.bot = bot_

    group = app_commands.Group(name="group", description="Manage your private group channels")

    async def _require_owner_in_text_channel(self, interaction: discord.Interaction):
        assert interaction.guild and interaction.channel
        row = await get_group_by_channel(interaction.guild.id, interaction.channel.id)
        if not row:
            return None, "This command must be used inside your group text channel."
        owner_id, channel_id, voice_channel_id, role_id, webhook_id, webhook_token, locked, last_active = row
        if interaction.user.id != owner_id and not interaction.user.guild_permissions.administrator:
            return None, "Only the group owner (or an admin) can use this command here."
        return row, None

    @group.command(name="create", description="Create your private group text + voice channels + webhook")
    @app_commands.describe(name="Group name (used for channel/role)")
    async def create(self, interaction: discord.Interaction, name: str):
        assert interaction.guild and isinstance(interaction.user, discord.Member)
        guild = interaction.guild
        member = interaction.user

        await interaction.response.defer(ephemeral=True)

        if not has_whitelist(member):
            return await interaction.followup.send("You must have the Whitelist role to create a group.", ephemeral=True)

        # 24h cooldown (persists in DB)
        last = await get_last_create(guild.id, member.id)
        if last:
            elapsed = now_ts() - last
            if elapsed < CREATE_COOLDOWN_SECONDS:
                remaining = CREATE_COOLDOWN_SECONDS - elapsed
                return await interaction.followup.send(
                    f"⏳ You can create a new group again in **{format_duration(remaining)}**.",
                    ephemeral=True,
                )

        existing = await get_group_by_owner(guild.id, member.id)
        if existing:
            return await interaction.followup.send(
                "You already own a group. Use `/group webhook` or `/group delete`.",
                ephemeral=True,
            )

        category = guild.get_channel(GROUPS_CATEGORY_ID)
        if not isinstance(category, discord.CategoryChannel):
            return await interaction.followup.send("Groups category is not configured correctly.", ephemeral=True)

        safe = sanitize_channel_name(name)
        text_name = f"grp-{safe}"
        voice_name = f"grp-voice-{safe}"

        group_role = None
        if USE_GROUP_ROLES:
            group_role = await guild.create_role(
                name=f"Group: {name[:90]}",
                reason=f"Group created by {member} ({member.id})",
                mentionable=False,
            )

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            member: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                connect=True,
                speak=True,
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                manage_webhooks=True,
                connect=True,
            ),
        }
        if group_role:
            overwrites[group_role] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                connect=True,
                speak=True,
            )

        # Create text channel
        text_channel = await guild.create_text_channel(
            name=text_name,
            category=category,
            overwrites=overwrites,
            reason=f"Group text channel created by {member} ({member.id})",
        )

        # Create voice channel
        voice_channel = await guild.create_voice_channel(
            name=voice_name,
            category=category,
            overwrites=overwrites,
            reason=f"Group voice channel created by {member} ({member.id})",
        )

        webhook = await text_channel.create_webhook(
            name="ChannelForge Webhook",
            reason="Auto-created by ChannelForge for group integrations",
        )

        await save_group_record(
            guild_id=guild.id,
            owner_id=member.id,
            channel_id=text_channel.id,
            voice_channel_id=voice_channel.id,
            role_id=group_role.id if group_role else None,
            webhook=webhook,
        )

        # Record cooldown AFTER successful creation
        await set_last_create(guild.id, member.id, now_ts())

        # DM webhook URL
        try:
            await member.send(
                f"✅ Your group is ready:\n"
                f"• Text: #{text_channel.name}\n"
                f"• Voice: {voice_channel.name}\n\n"
                f"🔗 Webhook URL (keep private):\n{webhook.url}\n\n"
                f"If it ever leaks, run `/group webhook_reset`."
            )
            dm_note = "I DM’d you the webhook URL."
        except discord.Forbidden:
            dm_note = "I couldn't DM you (your DMs are closed). Enable DMs, then use `/group webhook`."

        await log(guild, f"✅ Group created by <@{member.id}> — text <#{text_channel.id}> voice <#{voice_channel.id}>")
        await interaction.followup.send(
            f"Created your group:\n• Text: <#{text_channel.id}>\n• Voice: <#{voice_channel.id}>\n{dm_note}",
            ephemeral=True,
        )

    @group.command(name="add", description="Add a whitelisted member to your group")
    async def add(self, interaction: discord.Interaction, user: discord.Member):
        assert interaction.guild and isinstance(interaction.user, discord.Member)
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        if not has_whitelist(user):
            return await interaction.followup.send("That user is not whitelisted.", ephemeral=True)

        owner_id, channel_id, voice_channel_id, role_id, *_ = row
        channel = interaction.channel
        assert isinstance(channel, discord.TextChannel)

        if role_id and USE_GROUP_ROLES:
            role = interaction.guild.get_role(role_id)
            if role:
                await user.add_roles(role, reason=f"Added to group by {interaction.user} ({owner_id})")
        else:
            await channel.set_permissions(user, view_channel=True, send_messages=True, read_message_history=True)
            vc = interaction.guild.get_channel(voice_channel_id)
            if isinstance(vc, discord.VoiceChannel):
                await vc.set_permissions(user, view_channel=True, connect=True, speak=True)

        await set_last_active_by_owner(interaction.guild.id, owner_id)
        await interaction.followup.send(f"Added {user.mention} to this group.", ephemeral=True)

    @group.command(name="remove", description="Remove a member from your group")
    async def remove(self, interaction: discord.Interaction, user: discord.Member):
        assert interaction.guild
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        owner_id, channel_id, voice_channel_id, role_id, *_ = row
        channel = interaction.channel
        assert isinstance(channel, discord.TextChannel)

        if role_id and USE_GROUP_ROLES:
            role = interaction.guild.get_role(role_id)
            if role:
                await user.remove_roles(role, reason=f"Removed from group by {interaction.user} ({owner_id})")
        else:
            await channel.set_permissions(user, overwrite=None)
            vc = interaction.guild.get_channel(voice_channel_id)
            if isinstance(vc, discord.VoiceChannel):
                await vc.set_permissions(user, overwrite=None)

        await set_last_active_by_owner(interaction.guild.id, owner_id)
        await interaction.followup.send(f"Removed {user.mention} from this group.", ephemeral=True)

    @group.command(name="rename", description="Rename your group (text/voice/role)")
    @app_commands.describe(name="New group name")
    async def rename(self, interaction: discord.Interaction, name: str):
        assert interaction.guild
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        owner_id, channel_id, voice_channel_id, role_id, *_ = row
        safe = sanitize_channel_name(name)
        new_text = f"grp-{safe}"
        new_voice = f"grp-voice-{safe}"

        text_ch = interaction.guild.get_channel(channel_id)
        if isinstance(text_ch, discord.TextChannel):
            await text_ch.edit(name=new_text, reason="Group renamed by owner")

        voice_ch = interaction.guild.get_channel(voice_channel_id)
        if isinstance(voice_ch, discord.VoiceChannel):
            await voice_ch.edit(name=new_voice, reason="Group renamed by owner")

        if role_id and USE_GROUP_ROLES:
            role = interaction.guild.get_role(role_id)
            if role:
                await role.edit(name=f"Group: {name[:90]}", reason="Group renamed by owner")

        await set_last_active_by_owner(interaction.guild.id, owner_id)
        await interaction.followup.send(f"Group renamed to **{name}**.", ephemeral=True)

    @group.command(name="lock", description="Lock your group (prevents chatting/connecting for members)")
    async def lock(self, interaction: discord.Interaction):
        assert interaction.guild
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        owner_id, channel_id, voice_channel_id, role_id, *_ = row

        guild = interaction.guild
        text_ch = guild.get_channel(channel_id)
        voice_ch = guild.get_channel(voice_channel_id)

        if role_id and USE_GROUP_ROLES:
            role = guild.get_role(role_id)
            if role:
                if isinstance(text_ch, discord.TextChannel):
                    await text_ch.set_permissions(role, send_messages=False, reason="Group locked by owner")
                if isinstance(voice_ch, discord.VoiceChannel):
                    await voice_ch.set_permissions(role, connect=False, reason="Group locked by owner")
        else:
            if isinstance(text_ch, discord.TextChannel):
                for target, overwrite in list(text_ch.overwrites.items()):
                    if isinstance(target, discord.Member) and target.id not in {owner_id, guild.me.id}:
                        await text_ch.set_permissions(target, send_messages=False, reason="Group locked by owner")
            if isinstance(voice_ch, discord.VoiceChannel):
                for target, overwrite in list(voice_ch.overwrites.items()):
                    if isinstance(target, discord.Member) and target.id not in {owner_id, guild.me.id}:
                        await voice_ch.set_permissions(target, connect=False, reason="Group locked by owner")

        await set_locked(guild.id, owner_id, True)
        await set_last_active_by_owner(guild.id, owner_id)
        await interaction.followup.send("🔒 Group locked (members can’t chat/connect).", ephemeral=True)

    @group.command(name="unlock", description="Unlock your group (restores chatting/connecting)")
    async def unlock(self, interaction: discord.Interaction):
        assert interaction.guild
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        owner_id, channel_id, voice_channel_id, role_id, *_ = row

        guild = interaction.guild
        text_ch = guild.get_channel(channel_id)
        voice_ch = guild.get_channel(voice_channel_id)

        if role_id and USE_GROUP_ROLES:
            role = guild.get_role(role_id)
            if role:
                if isinstance(text_ch, discord.TextChannel):
                    await text_ch.set_permissions(role, send_messages=True, reason="Group unlocked by owner")
                if isinstance(voice_ch, discord.VoiceChannel):
                    await voice_ch.set_permissions(role, connect=True, reason="Group unlocked by owner")
        else:
            if isinstance(text_ch, discord.TextChannel):
                for target, overwrite in list(text_ch.overwrites.items()):
                    if isinstance(target, discord.Member) and target.id not in {owner_id, guild.me.id}:
                        await text_ch.set_permissions(target, send_messages=True, reason="Group unlocked by owner")
            if isinstance(voice_ch, discord.VoiceChannel):
                for target, overwrite in list(voice_ch.overwrites.items()):
                    if isinstance(target, discord.Member) and target.id not in {owner_id, guild.me.id}:
                        await voice_ch.set_permissions(target, connect=True, reason="Group unlocked by owner")

        await set_locked(guild.id, owner_id, False)
        await set_last_active_by_owner(guild.id, owner_id)
        await interaction.followup.send("🔓 Group unlocked.", ephemeral=True)

    @group.command(name="webhook", description="DM me the webhook URL for this group")
    async def webhook(self, interaction: discord.Interaction):
        assert interaction.guild
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        owner_id, channel_id, voice_channel_id, role_id, webhook_id, webhook_token, *_ = row
        if not webhook_id or not webhook_token:
            return await interaction.followup.send("No webhook is stored for this group.", ephemeral=True)

        url = f"https://discord.com/api/webhooks/{webhook_id}/{webhook_token}"

        try:
            await interaction.user.send(f"🔗 Webhook URL for <#{interaction.channel.id}>:\n{url}")
            await interaction.followup.send("I DM’d you the webhook URL.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("I couldn't DM you (DMs disabled). Enable DMs and try again.", ephemeral=True)

        await set_last_active_by_owner(interaction.guild.id, owner_id)

    @group.command(name="webhook_reset", description="Rotate (reset) the webhook for this group")
    async def webhook_reset(self, interaction: discord.Interaction):
        assert interaction.guild
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        owner_id, channel_id, voice_channel_id, role_id, webhook_id, webhook_token, *_ = row
        channel = interaction.channel
        assert isinstance(channel, discord.TextChannel)

        if webhook_id and webhook_token:
            try:
                old = discord.Webhook.from_url(
                    f"https://discord.com/api/webhooks/{webhook_id}/{webhook_token}",
                    client=bot,
                )
                await old.delete(reason="Webhook rotated by owner")
            except Exception:
                pass

        new_hook = await channel.create_webhook(name="ChannelForge Webhook", reason="Rotated by ChannelForge for security")
        await update_webhook(interaction.guild.id, owner_id, new_hook)

        try:
            await interaction.user.send(f"✅ New webhook for <#{channel.id}>:\n{new_hook.url}")
            await interaction.followup.send("Webhook rotated. I DM’d you the new URL.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("Webhook rotated, but I couldn't DM you. Enable DMs and run `/group webhook`.", ephemeral=True)

    @group.command(name="transfer", description="Transfer group ownership to another whitelisted member")
    async def transfer(self, interaction: discord.Interaction, user: discord.Member):
        assert interaction.guild
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        if not has_whitelist(user):
            return await interaction.followup.send("That user is not whitelisted.", ephemeral=True)

        old_owner_id = row[0]
        await update_owner(interaction.guild.id, old_owner_id, user.id)
        await set_last_active_by_owner(interaction.guild.id, user.id)
        await interaction.followup.send(f"Ownership transferred to {user.mention}.", ephemeral=True)

    @group.command(name="delete", description="Delete this group (owner/admin only)")
    async def delete(self, interaction: discord.Interaction):
        assert interaction.guild
        await interaction.response.defer(ephemeral=True)

        row, err = await self._require_owner_in_text_channel(interaction)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        owner_id, channel_id, voice_channel_id, role_id, webhook_id, webhook_token, *_ = row
        guild = interaction.guild

        await interaction.followup.send("Deleting this group now.", ephemeral=True)

        await cleanup_group_resources(
            guild=guild,
            owner_id=owner_id,
            channel_id=channel_id,
            voice_channel_id=voice_channel_id,
            role_id=role_id,
            webhook_id=webhook_id,
            webhook_token=webhook_token,
            reason="Group deleted by owner",
        )

        await log(guild, f"🗑️ Group deleted by <@{interaction.user.id}> — text <#{channel_id}> voice <#{voice_channel_id}>")


# Auto-delete group when owner leaves the server
@bot.event
async def on_member_remove(member: discord.Member):
    if member.guild.id != GUILD_ID:
        return

    row = await get_group_by_owner_only(member.guild.id, member.id)
    if not row:
        return

    channel_id, voice_channel_id, role_id, webhook_id, webhook_token, locked, last_active = row

    await cleanup_group_resources(
        guild=member.guild,
        owner_id=member.id,
        channel_id=channel_id,
        voice_channel_id=voice_channel_id,
        role_id=role_id,
        webhook_id=webhook_id,
        webhook_token=webhook_token,
        reason="Group owner left server (auto-cleanup)",
    )

    await log(member.guild, f"🧹 Auto-cleanup: owner <@{member.id}> left — deleted group")


# Track activity: any message in a group text channel updates last_active
@bot.event
async def on_message(message: discord.Message):
    try:
        if message.guild and message.guild.id == GUILD_ID and isinstance(message.channel, discord.TextChannel):
            row = await get_group_by_channel(message.guild.id, message.channel.id)
            if row and not message.author.bot:
                await set_last_active_by_channel(message.guild.id, message.channel.id)
    finally:
        # not using prefix commands, but keep this safe
        await bot.process_commands(message)


async def cleanup_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            guild = bot.get_guild(GUILD_ID)
            if guild:
                cutoff = now_ts() - (AUTO_DELETE_DAYS * 24 * 60 * 60)

                async with aiosqlite.connect(DB_PATH) as db:
                    async with db.execute(
                        """
                        SELECT owner_id, channel_id, voice_channel_id, role_id, webhook_id, webhook_token, last_active
                        FROM groups
                        WHERE guild_id=?
                        """,
                        (GUILD_ID,),
                    ) as cur:
                        rows = await cur.fetchall()

                for owner_id, channel_id, voice_channel_id, role_id, webhook_id, webhook_token, last_active in rows:
                    if not last_active:
                        last_active = 0

                    if last_active > cutoff:
                        continue  # recently active

                    # Check "empty" conditions:
                    # 1) voice channel has no connected members
                    vc = guild.get_channel(voice_channel_id) if voice_channel_id else None
                    vc_empty = True
                    if isinstance(vc, discord.VoiceChannel):
                        vc_empty = (len(vc.members) == 0)

                    # 2) group has no extra members beyond owner (role-based preferred)
                    no_extra_members = True
                    if role_id and USE_GROUP_ROLES:
                        role = guild.get_role(role_id)
                        if role:
                            member_ids = {m.id for m in role.members}
                            # allow owner to be the only member
                            no_extra_members = (member_ids.issubset({owner_id}) or len(member_ids - {owner_id}) == 0)
                    else:
                        # If not using roles, we can't reliably list members with overwrites,
                        # so we treat it as "no extra members" (conservative) and rely on vc_empty + inactivity.
                        no_extra_members = True

                    if vc_empty and no_extra_members:
                        await cleanup_group_resources(
                            guild=guild,
                            owner_id=owner_id,
                            channel_id=channel_id,
                            voice_channel_id=voice_channel_id,
                            role_id=role_id,
                            webhook_id=webhook_id,
                            webhook_token=webhook_token,
                            reason=f"Auto-delete: empty + inactive for {AUTO_DELETE_DAYS} days",
                        )
                        await log(guild, f"🧹 Auto-deleted empty group (owner <@{owner_id}>) after {AUTO_DELETE_DAYS} days inactive.")
        except Exception as e:
            guild = bot.get_guild(GUILD_ID)
            if guild:
                await log(guild, f"⚠️ Cleanup loop error: `{type(e).__name__}: {e}`")

        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)


@bot.event
async def on_ready():
    await init_db()

    guild = discord.Object(id=GUILD_ID)
    bot.tree.copy_global_to(guild=guild)
    await bot.tree.sync(guild=guild)

    # start cleanup loop once
    if not hasattr(bot, "_cleanup_task"):
        bot._cleanup_task = asyncio.create_task(cleanup_loop())

    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


async def main():
    async with bot:
        await bot.add_cog(Group(bot))
        await bot.start(TOKEN)


if __name__ == "__main__":
    if not TOKEN or not GUILD_ID:
        raise SystemExit("Missing DISCORD_TOKEN or GUILD_ID in .env")
    asyncio.run(main())