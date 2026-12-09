import asyncio
import os
from datetime import datetime
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv

import apiClass
import database


load_dotenv()

RANK_NAMES = [
    "Copper",
    "Bronze",
    "Silver",
    "Gold",
    "Platinum",
    "Emerald",
    "Diamond",
    "Champion",
]
BAN_CHECK_ROLE_ID = int(os.getenv("BAN_CHECK_ROLE_ID", "1154730280104509502"))
LEADERBOARD_PAGE_SIZE = 10
LEADERBOARD_CONCURRENCY = max(
    1,
    int(os.getenv("R6DATA_MAX_CONCURRENT_REQUESTS", "4")),
)
RANK_ORDER = {
    rank.casefold(): position
    for position, rank in enumerate(RANK_NAMES)
}


def _number(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(",", "").strip())
        except ValueError:
            return None
    return None


def _rank_position(rank_name: str) -> int:
    rank_parts = rank_name.replace("-", " ").split()
    if not rank_parts:
        return -1
    rank_tier = rank_parts[0].casefold()
    return RANK_ORDER.get(rank_tier, -1)


def _sort_leaderboard_entries(
    entries: list[dict],
    category: str,
) -> None:
    entries.sort(
        key=lambda entry: entry["ubisoft_name"].casefold()
    )
    if category == "kd":
        entries.sort(
            key=lambda entry: (
                entry["kd"] is not None,
                entry["kd"] if entry["kd"] is not None else -1,
            ),
            reverse=True,
        )
        return

    entries.sort(
        key=lambda entry: (
            _rank_position(entry["rank_name"]),
            entry["points"] is not None,
            entry["points"] if entry["points"] is not None else -1,
        ),
        reverse=True,
    )


class LeaderboardView(discord.ui.View):
    def __init__(
        self,
        author_id: int,
        guild_name: str,
        category: str,
        entries: list[dict],
        failed_count: int,
    ):
        super().__init__(timeout=180, disable_on_timeout=True)
        self.author_id = author_id
        self.guild_name = guild_name
        self.category = category
        self.entries = entries
        self.failed_count = failed_count
        self.current_page = 0
        self.page_count = max(
            1,
            (
                len(entries) + LEADERBOARD_PAGE_SIZE - 1
            ) // LEADERBOARD_PAGE_SIZE,
        )
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.previous_button.disabled = self.current_page == 0
        self.next_button.disabled = (
            self.current_page >= self.page_count - 1
        )

    def build_embed(self) -> discord.Embed:
        start = self.current_page * LEADERBOARD_PAGE_SIZE
        page_entries = self.entries[
            start:start + LEADERBOARD_PAGE_SIZE
        ]
        lines = []
        for offset, entry in enumerate(page_entries, start=start + 1):
            ubisoft_name = discord.utils.escape_markdown(
                entry["ubisoft_name"]
            )
            if self.category == "kd":
                kd = entry["kd"]
                result = f"**{kd:.2f} KD**" if kd is not None else "**N/A**"
            else:
                points = entry["points"]
                points_text = (
                    f"{points:,.0f} RP" if points is not None else "N/A"
                )
                result = (
                    f"**{entry['rank_name']}** - **{points_text}**"
                )
            lines.append(
                f"**{offset}.** {ubisoft_name} - {result}"
            )

        title_category = "KD" if self.category == "kd" else "Rank"
        embed = discord.Embed(
            title=f"{self.guild_name} {title_category} Leaderboard",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        footer = (
            f"Page {self.current_page + 1}/{self.page_count} | "
            f"{len(self.entries)} linked players"
        )
        if self.failed_count:
            footer += f" | {self.failed_count} stats unavailable"
        embed.set_footer(text=footer)
        return embed

    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        return interaction.user.id == self.author_id

    async def on_check_failure(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await interaction.response.send_message(
            "Only the person who opened this leaderboard can change pages.",
            ephemeral=True,
        )

    @discord.ui.button(
        emoji="⬅️",
        style=discord.ButtonStyle.secondary,
    )
    async def previous_button(
        self,
        button: discord.ui.Button,
        interaction: discord.Interaction,
    ):
        self.current_page -= 1
        self._sync_buttons()
        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
        )

    @discord.ui.button(
        emoji="➡️",
        style=discord.ButtonStyle.secondary,
    )
    async def next_button(
        self,
        button: discord.ui.Button,
        interaction: discord.Interaction,
    ):
        self.current_page += 1
        self._sync_buttons()
        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
        )


class Comms(commands.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot
        self.r6 = bot.r6data
        self.cache = bot.r6cache

    def _is_owner(self, ctx: discord.ApplicationContext) -> bool:
        return ctx.author.id == self.bot.owner_id

    @staticmethod
    def _is_admin(ctx: discord.ApplicationContext) -> bool:
        permissions = getattr(ctx.author, "guild_permissions", None)
        return bool(permissions and permissions.administrator)

    @staticmethod
    def _linked_member_count(guild: discord.Guild) -> int:
        linked_ids = {
            link["discord_id"]
            for link in database.get_all_links()
        }
        return sum(
            1
            for member in guild.members
            if not member.bot and member.id in linked_ids
        )

    async def _deny(self, ctx: discord.ApplicationContext) -> None:
        await ctx.respond(
            "You do not have permission to use this command.",
            ephemeral=True,
        )

    @discord.slash_command(
        name="load",
        description="Load any bot cogs that are not loaded yet.",
    )
    async def load(self, ctx: discord.ApplicationContext):
        if not self._is_owner(ctx):
            await self._deny(ctx)
            return

        loaded = []
        for path in sorted(Path("cogs").glob("*.py")):
            extension = f"cogs.{path.stem}"
            if extension not in self.bot.extensions:
                self.bot.load_extension(extension)
                loaded.append(extension)

        message = ", ".join(loaded) if loaded else "All cogs are already loaded."
        await ctx.respond(message, ephemeral=True)

    @discord.slash_command(
        name="reload",
        description="Refresh the stats cache and update rank roles now.",
    )
    async def reload(self, ctx: discord.ApplicationContext):
        if not self._is_owner(ctx):
            await self._deny(ctx)
            return

        await ctx.defer(ephemeral=True)
        await self.bot.run_role_update()
        await ctx.followup.send(
            "Stats cache and rank roles have been updated.",
            ephemeral=True,
        )

    @discord.slash_command(
        name="addmoderator",
        description="Give a Discord user access to the dashboard backend.",
    )
    @discord.option(
        "user",
        discord.User,
        description="User who should become a bot moderator.",
    )
    async def addmoderator(
        self,
        ctx: discord.ApplicationContext,
        user: discord.User,
    ):
        if not self._is_owner(ctx):
            await self._deny(ctx)
            return

        database.add_bot_moderator(
            discord_id=user.id,
            discord_name=str(user),
            added_by=ctx.author.id,
        )
        await ctx.respond(
            f"**{user}** can now access the dashboard backend.",
            ephemeral=True,
        )

    @discord.slash_command(
        name="remove",
        description="Fjern et medlems link",
    )
    @discord.guild_only()
    @discord.option(
        "member",
        discord.Member,
        description="Medlem hvis link skal fjernes @medlem",
    )
    async def remove(
        self,
        ctx: discord.ApplicationContext,
        member: discord.Member,
    ):
        if not (self._is_owner(ctx) or self._is_admin(ctx)):
            await self._deny(ctx)
            return
        if member.bot:
            await ctx.respond(
                "Du kan ik fjerne link fra en bot",
                ephemeral=True,
            )
            return

        removed = database.delete_link(member.id)
        if removed is None:
            await ctx.respond(
                f"{member} har ik nogen linket konto",
                ephemeral=True,
            )
            return

        self._write_log(
            f"{ctx.author} removed {removed['ubisoft_name']} "
            f"| Discord ID: {member.id}"
        )

        rank_roles = [role for role in member.roles if role.name in RANK_NAMES]
        if rank_roles:
            try:
                await member.remove_roles(
                    *rank_roles,
                    reason=f"Link fjernet af {ctx.author}",
                )
            except discord.Forbidden:
                await ctx.respond(
                    "Database linket blev fjernet men jeg ka ik fjerne "
                    "medlemmets rank rolle",
                    ephemeral=True,
                )
                return

        await ctx.respond(
            f"Fjernet linket til **{removed['ubisoft_name']}**.",
            ephemeral=True,
        )

    @discord.slash_command(
        name="bugreport",
        description="Send a bug report to the bot owner.",
    )
    @discord.option("message", str, description="Describe the problem.")
    async def bugreport(
        self,
        ctx: discord.ApplicationContext,
        message: str,
    ):
        ticket = database.create_ticket(
            reporter_id=ctx.author.id,
            reporter_name=str(ctx.author),
            guild_id=ctx.guild.id if ctx.guild else None,
            guild_name=ctx.guild.name if ctx.guild else None,
            message=message,
        )
        owner = await self.bot.fetch_user(self.bot.owner_id)
        embed = discord.Embed(
            title=f"Bug Report #{ticket['id']}",
            description=message,
            color=discord.Color.red(),
        )
        embed.set_footer(
            text=f"Reported by {ctx.author} (ID: {ctx.author.id})"
        )

        try:
            await owner.send(embed=embed)
        except discord.Forbidden:
            await ctx.respond(
                "I could not send the bug report. Please try again later.",
                ephemeral=True,
            )
            return

        await ctx.respond(
            f"Your bug report was opened as ticket #{ticket['id']}.",
            ephemeral=True,
        )

    @discord.slash_command(
        name="stats",
        description="Show Rainbow Six Siege stats for a player.",
    )
    @discord.option("player", str, description="Ubisoft account name.")
    async def stats(
        self,
        ctx: discord.ApplicationContext,
        player: str,
    ):
        await ctx.defer()
        try:
            summary = await self.cache.get_player_summary(player)
            rank = await self.cache.get_rank(player)
        except apiClass.R6DataError as error:
            await ctx.followup.send(str(error), ephemeral=True)
            return

        embed = discord.Embed(
            title=summary["ubisoft_name"],
            color=discord.Color.red(),
        )
        embed.add_field(name="Rank", value=rank["name"], inline=True)
        embed.add_field(
            name="Rank points",
            value=rank["points"],
            inline=True,
        )
        embed.add_field(name="KD", value=summary["kd"], inline=True)
        embed.add_field(
            name="Win/loss ratio",
            value=summary["win_loss"],
            inline=True,
        )
        embed.add_field(
            name="Headshot accuracy",
            value=summary["headshot_percentage"],
            inline=True,
        )
        embed.add_field(
            name="Matches",
            value=summary["matches"],
            inline=True,
        )
        if rank["image_url"]:
            embed.set_thumbnail(url=rank["image_url"])
        await ctx.followup.send(embed=embed)

    async def _fetch_leaderboard_entries(
        self,
        linked_members: list[tuple[discord.Member, dict]],
        category: str,
    ) -> tuple[list[dict], int]:
        queue = asyncio.Queue()
        for member, link in linked_members:
            queue.put_nowait((member, link))

        entries = []
        failed_count = 0

        async def worker() -> None:
            nonlocal failed_count
            while True:
                try:
                    member, link = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return

                entry = {
                    "member": member,
                    "ubisoft_name": self.cache.get_link_name(link),
                    "rank_name": "Unavailable",
                    "points": None,
                    "kd": None,
                    "failed": False,
                }
                include_entry = False
                try:
                    if category == "kd":
                        summary = await self.cache.get_link_summary(link)
                        entry["ubisoft_name"] = summary["ubisoft_name"]
                        entry["kd"] = _number(summary["kd"])
                        include_entry = True
                    else:
                        rank = await self.cache.get_link_rank(link)
                        points = _number(rank["points"])
                        if points is not None and points > 0:
                            entry["rank_name"] = str(rank["name"])
                            entry["points"] = points
                            include_entry = True
                except apiClass.R6DataError as error:
                    entry["failed"] = True
                    failed_count += 1
                    print(
                        f"Could not fetch {category} leaderboard stats for "
                        f"{link['ubisoft_name']}: {error}"
                    )
                finally:
                    if include_entry:
                        entries.append(entry)
                    queue.task_done()

        worker_count = min(
            LEADERBOARD_CONCURRENCY,
            len(linked_members),
        )
        await asyncio.gather(*(worker() for _ in range(worker_count)))
        _sort_leaderboard_entries(entries, category)
        return entries, failed_count

    @discord.slash_command(
        name="leaderboard",
        description="Show linked players ranked by rank points or KD.",
    )
    @discord.guild_only()
    @discord.option(
        "category",
        str,
        description="Choose whether to sort the leaderboard by rank or KD.",
        choices=[
            discord.OptionChoice("Rank", "rank"),
            discord.OptionChoice("KD", "kd"),
        ],
        default="rank",
    )
    async def leaderboard(
        self,
        ctx: discord.ApplicationContext,
        category: str = "rank",
    ):
        guild = ctx.guild
        if guild is None:
            await ctx.respond(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return
        settings = database.get_guild_settings(guild.id, guild.name)
        if not settings["leaderboard_enabled"]:
            await ctx.respond(
                "The leaderboard is disabled for this server.",
                ephemeral=True,
            )
            return

        await ctx.defer()
        links_by_discord_id = {
            link["discord_id"]: link
            for link in database.get_all_links()
        }
        linked_members = [
            (member, links_by_discord_id[member.id])
            for member in guild.members
            if not member.bot and member.id in links_by_discord_id
        ]
        if not linked_members:
            await ctx.followup.send(
                "No linked users were found in this server."
            )
            return

        entries, failed_count = await self._fetch_leaderboard_entries(
            linked_members,
            category,
        )
        if not entries:
            if category == "rank":
                await ctx.followup.send(
                    "No linked users with rank points were found in this server."
                )
            else:
                await ctx.followup.send(
                    "No cached leaderboard stats were found in this server."
                )
            return

        view = LeaderboardView(
            author_id=ctx.author.id,
            guild_name=guild.name,
            category=category,
            entries=entries,
            failed_count=failed_count,
        )
        await ctx.followup.send(
            embed=view.build_embed(),
            view=view if view.page_count > 1 else None,
            wait=True,
        )

    @discord.slash_command(
        name="r6help",
        description="Show the bot's slash commands.",
    )
    async def r6_help(self, ctx: discord.ApplicationContext):
        embed = discord.Embed(
            title="R6 Bot Help",
            color=discord.Color.red(),
        )
        embed.add_field(
            name="/link username",
            value="Link your Ubisoft account.",
            inline=False,
        )
        embed.add_field(
            name="/unlink",
            value="Remove your linked account.",
            inline=False,
        )
        embed.add_field(
            name="/minrank",
            value="Show the rank for your linked account.",
            inline=False,
        )
        embed.add_field(
            name="/stats player",
            value="Show a player's current stats.",
            inline=False,
        )
        embed.add_field(
            name="/leaderboard [category]",
            value="Rank linked server members by rank points or KD.",
            inline=False,
        )
        embed.add_field(
            name="/bugreport message",
            value="Send a problem report to the owner.",
            inline=False,
        )
        await ctx.respond(embed=embed, ephemeral=True)

    @discord.slash_command(
        name="link",
        description="Link your Discord user to a Ubisoft account.",
    )
    @discord.guild_only()
    @discord.option("username", str, description="Your Ubisoft account name.")
    async def link(
        self,
        ctx: discord.ApplicationContext,
        username: str,
    ):
        if database.get_link(ctx.author.id):
            await ctx.respond(
                "You have already linked an account.",
                ephemeral=True,
            )
            return

        guild = ctx.guild
        settings = None
        if guild is not None:
            settings = database.get_guild_settings(guild.id, guild.name)
            linked_count = self._linked_member_count(guild)
            linked_limit = int(settings["effective_linked_user_limit"])
            if linked_count >= linked_limit:
                plan_name = "premium" if settings["is_premium"] else "free"
                await ctx.respond(
                    "This server has reached its "
                    f"{plan_name} linked-user limit "
                    f"({linked_limit}). Upgrade from the dashboard "
                    "to add more linked users.",
                    ephemeral=True,
                )
                return

        await ctx.defer(ephemeral=True)
        try:
            account = await self.r6.resolve_account(username)
            link = database.create_link(
                discord_id=ctx.author.id,
                discord_name=str(ctx.author),
                ubisoft_id=account["ubisoft_id"],
                ubisoft_name=account["ubisoft_name"],
                platform=account["platform"],
            )
            self.cache.store_full_stats(link, account["payload"])
        except database.LinkAlreadyExistsError:
            await ctx.followup.send(
                "You have already linked an account.",
                ephemeral=True,
            )
            return
        except database.UbisoftAccountAlreadyLinkedError:
            await ctx.followup.send(
                "This Ubisoft account is already linked to another user.",
                ephemeral=True,
            )
            return
        except apiClass.R6DataError as error:
            await ctx.followup.send(str(error), ephemeral=True)
            return

        self._write_log(
            f"{ctx.author} linked {account['ubisoft_name']} "
            f"| Ubisoft ID: {account['ubisoft_id']}"
        )

        if settings is None or settings["nickname_sync_enabled"]:
            try:
                await ctx.author.edit(nick=account["ubisoft_name"])
            except (discord.Forbidden, discord.HTTPException):
                pass

        await ctx.followup.send(
            f"Your Ubisoft account **{account['ubisoft_name']}** is now linked.",
            ephemeral=True,
        )

    @discord.slash_command(
        name="unlink",
        description="Remove your linked Ubisoft account.",
    )
    @discord.guild_only()
    async def unlink(self, ctx: discord.ApplicationContext):
        removed = database.delete_link(ctx.author.id)
        if removed is None:
            await ctx.respond(
                "You have not linked an account.",
                ephemeral=True,
            )
            return

        self._write_log(
            f"{ctx.author} removed {removed['ubisoft_name']} "
            f"| Discord ID: {ctx.author.id}"
        )

        rank_roles = [
            role for role in ctx.author.roles if role.name in RANK_NAMES
        ]
        if rank_roles:
            try:
                await ctx.author.remove_roles(
                    *rank_roles,
                    reason="Ubisoft account unlinked",
                )
            except discord.Forbidden:
                pass

        if ctx.guild is None or database.get_guild_settings(
            ctx.guild.id,
            ctx.guild.name,
        )["nickname_sync_enabled"]:
            try:
                await ctx.author.edit(nick=None)
            except (discord.Forbidden, discord.HTTPException):
                pass

        await ctx.respond(
            f"Removed the link to **{removed['ubisoft_name']}**.",
            ephemeral=True,
        )

    @discord.slash_command(
        name="minrank",
        description="Show your linked account's rank.",
    )
    async def minrank(self, ctx: discord.ApplicationContext):
        link = database.get_link(ctx.author.id)
        if link is None:
            await ctx.respond(
                "You have not linked an account.",
                ephemeral=True,
            )
            return

        await ctx.defer()
        try:
            rank = await self.cache.get_link_rank(link, allow_api=False)
        except apiClass.R6DataError as error:
            await ctx.followup.send(str(error), ephemeral=True)
            return

        embed = discord.Embed(
            title=f"{link['ubisoft_name']}'s Rank",
            color=discord.Color.red(),
        )
        embed.add_field(name="Rank", value=rank["name"], inline=True)
        embed.add_field(
            name="Rank points",
            value=rank["points"],
            inline=True,
        )
        if rank["image_url"]:
            embed.set_thumbnail(url=rank["image_url"])
        await ctx.followup.send(embed=embed)

    @discord.slash_command(
        name="checkban",
        description="Check bans for a member's linked account.",
    )
    @discord.guild_only()
    @discord.option(
        "member",
        discord.Member,
        description="Member whose account should be checked.",
    )
    async def checkban(
        self,
        ctx: discord.ApplicationContext,
        member: discord.Member,
    ):
        role_ids = {role.id for role in getattr(ctx.author, "roles", [])}
        settings = database.get_guild_settings(ctx.guild.id, ctx.guild.name)
        ban_check_role_id = settings["ban_check_role_id"] or BAN_CHECK_ROLE_ID
        allowed = (
            self._is_owner(ctx)
            or self._is_admin(ctx)
            or ban_check_role_id in role_ids
        )
        if not allowed:
            await self._deny(ctx)
            return

        link = database.get_link(member.id)
        if link is None:
            await ctx.respond(
                "This member has not linked a Ubisoft account.",
                ephemeral=True,
            )
            return

        await ctx.defer()
        try:
            ban = await self.cache.get_link_ban(link)
        except apiClass.R6DataError as error:
            await ctx.followup.send(str(error), ephemeral=True)
            return

        if ban is None:
            await ctx.followup.send(
                f"**{member.display_name}** has no registered bans."
            )
            return

        embed = discord.Embed(
            title=f"Ban status for {member.display_name}",
            color=(
                discord.Color.red()
                if ban["active"]
                else discord.Color.green()
            ),
        )
        embed.add_field(
            name="Reason",
            value=ban["reason"],
            inline=False,
        )
        embed.add_field(
            name="Status",
            value="Active" if ban["active"] else "Udløbet",
            inline=False,
        )
        await ctx.followup.send(embed=embed)

    @staticmethod
    def _write_log(message: str) -> None:
        with open("linklogs.txt", "a", encoding="utf-8") as log_file:
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            log_file.write(f"{timestamp} - {message}\n")


def setup(bot: discord.Bot):
    bot.add_cog(Comms(bot))
