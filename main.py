import asyncio
import os
import time
from datetime import datetime
from pathlib import Path

import discord
from discord.ext import tasks
from dotenv import load_dotenv

import apiClass
import database
import stats_cache


load_dotenv()

TOKEN = os.getenv("DISCTOKEN")
API_KEY = os.getenv("APIKEY")
OWNER_ID = int(os.getenv("OWNER_ID", "1416884702370988052"))
ROLE_UPDATE_CONCURRENCY = max(
    1,
    int(os.getenv("ROLE_UPDATE_CONCURRENCY", "8")),
)
ROLE_UPDATE_INTERVAL_MINUTES = max(
    5,
    int(os.getenv("ROLE_UPDATE_INTERVAL_MINUTES", "360")),
)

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

intents = discord.Intents.default()
intents.members = True

bot = discord.Bot(
    auto_sync_commands=False,
    intents=intents,
    owner_id=OWNER_ID,
)
bot.r6data = apiClass.R6DataAPI(API_KEY)
bot.r6cache = stats_cache.R6StatsCache(bot.r6data)
_role_update_task: asyncio.Task | None = None
_cache_update_task: asyncio.Task | None = None
_cache_update_requested = False
_commands_synced = False


def normalize_rank_tier(rank: str) -> str | None:
    rank_tier = rank.replace("-", " ").split()[0].capitalize()
    return rank_tier if rank_tier in RANK_NAMES else None


async def update_member_role(
    member: discord.Member,
    rank_role: discord.Role,
) -> str:
    current_rank_roles = [
        role for role in member.roles if role.name in RANK_NAMES
    ]
    if (
        len(current_rank_roles) == 1
        and current_rank_roles[0].id == rank_role.id
    ):
        return "unchanged"

    new_roles = [
        role
        for role in member.roles
        if not role.is_default() and role.name not in RANK_NAMES
    ]
    new_roles.append(rank_role)
    try:
        await member.edit(roles=new_roles, reason="R6 rank updated")
        return "updated"
    except (discord.Forbidden, discord.HTTPException) as error:
        print(
            f"Could not update roles for {member.display_name}: {error}"
        )
        return "failed"


async def fetch_account_ranks(
    accounts: dict[str, dict],
) -> tuple[dict[str, str], int]:
    queue = asyncio.Queue()
    for ubisoft_id, account in accounts.items():
        queue.put_nowait((ubisoft_id, account["link"]))

    ranks: dict[str, str] = {}
    failures = 0

    async def worker() -> None:
        nonlocal failures
        while True:
            try:
                ubisoft_id, link = queue.get_nowait()
            except asyncio.QueueEmpty:
                return

            try:
                rank = await bot.r6cache.get_link_rank(
                    link,
                    allow_api=False,
                )
                rank_tier = normalize_rank_tier(rank["name"])
                if rank_tier is None:
                    failures += 1
                    print(
                        f"Unknown rank {rank['name']} for "
                        f"{link['ubisoft_name']}"
                    )
                else:
                    ranks[ubisoft_id] = rank_tier
            except apiClass.R6DataError as error:
                failures += 1
                print(
                    f"Could not fetch rank for "
                    f"{link['ubisoft_name']}: {error}"
                )
            finally:
                queue.task_done()

    worker_count = min(ROLE_UPDATE_CONCURRENCY, len(accounts))
    await asyncio.gather(*(worker() for _ in range(worker_count)))
    return ranks, failures


async def resolve_rank_roles(
    accounts: dict[str, dict],
    ranks: dict[str, str],
) -> tuple[
    dict[tuple[int, str], discord.Role],
    int,
    set[tuple[int, str]],
]:
    required_roles: dict[int, tuple[discord.Guild, set[str]]] = {}
    for ubisoft_id, rank_tier in ranks.items():
        for guild, _member in accounts[ubisoft_id]["members"]:
            if guild.id not in required_roles:
                required_roles[guild.id] = (guild, set())
            required_roles[guild.id][1].add(rank_tier)

    role_cache: dict[tuple[int, str], discord.Role] = {}
    unavailable_roles: set[tuple[int, str]] = set()
    created = 0
    for guild, rank_tiers in required_roles.values():
        roles_by_name = {
            role.name: role
            for role in guild.roles
            if role.name in RANK_NAMES
        }
        for rank_tier in rank_tiers:
            role = roles_by_name.get(rank_tier)
            if role is None:
                try:
                    role = await guild.create_role(
                        name=rank_tier,
                        reason="R6 rank role",
                    )
                    created += 1
                except (discord.Forbidden, discord.HTTPException) as error:
                    print(
                        f"Could not create {rank_tier} in "
                        f"{guild.name}: {error}"
                    )
                    unavailable_roles.add((guild.id, rank_tier))
                    continue
            role_cache[(guild.id, rank_tier)] = role

    return role_cache, created, unavailable_roles


async def run_role_update() -> dict[str, int]:
    await update_all_cache()
    started_at = time.monotonic()
    print(f"Updating roles | {datetime.now():%Y-%m-%d %H:%M:%S}")
    links = database.get_all_links()
    accounts: dict[str, dict] = {}

    for link in links:
        members = []
        for guild in bot.guilds:
            member = guild.get_member(link["discord_id"])
            if member is not None and not member.bot:
                members.append((guild, member))

        if members:
            accounts[link["ubisoft_id"]] = {
                "link": link,
                "members": members,
            }

    if not accounts:
        result = {
            "accounts": 0,
            "memberships": 0,
            "updated": 0,
            "unchanged": 0,
            "failed": 0,
            "roles_created": 0,
        }
        print("Finished updating roles: no linked members are in bot guilds")
        return result

    ranks, fetch_failures = await fetch_account_ranks(accounts)
    role_cache, roles_created, unavailable_roles = (
        await resolve_rank_roles(accounts, ranks)
    )

    semaphore = asyncio.Semaphore(ROLE_UPDATE_CONCURRENCY)

    async def apply_role(
        member: discord.Member,
        rank_role: discord.Role,
    ) -> str:
        async with semaphore:
            return await update_member_role(member, rank_role)

    operations = []
    unavailable_memberships = 0
    for ubisoft_id, rank_tier in ranks.items():
        for guild, member in accounts[ubisoft_id]["members"]:
            role_key = (guild.id, rank_tier)
            if role_key in unavailable_roles:
                unavailable_memberships += 1
                continue
            operations.append(
                apply_role(
                    member,
                    role_cache[role_key],
                )
            )

    outcomes = await asyncio.gather(*operations)
    result = {
        "accounts": len(accounts),
        "memberships": sum(
            len(account["members"]) for account in accounts.values()
        ),
        "updated": outcomes.count("updated"),
        "unchanged": outcomes.count("unchanged"),
        "failed": (
            outcomes.count("failed")
            + fetch_failures
            + unavailable_memberships
        ),
        "roles_created": roles_created,
    }
    elapsed = time.monotonic() - started_at
    print(
        "Finished updating roles: "
        f"{result['accounts']} accounts, "
        f"{result['memberships']} memberships, "
        f"{result['updated']} updated, "
        f"{result['unchanged']} unchanged, "
        f"{result['failed']} failed, "
        f"{result['roles_created']} roles created "
        f"in {elapsed:.1f}s"
    )
    return result


async def update_all_roles() -> dict[str, int]:
    global _role_update_task

    if _role_update_task is not None and not _role_update_task.done():
        print("Role update already running; joining the current update")
        return await asyncio.shield(_role_update_task)

    task = asyncio.create_task(run_role_update())
    _role_update_task = task
    try:
        return await asyncio.shield(task)
    finally:
        if _role_update_task is task:
            _role_update_task = None


bot.run_role_update = update_all_roles


async def run_cache_update() -> dict[str, int]:
    started_at = time.monotonic()
    print(f"Refreshing stats cache | {datetime.now():%Y-%m-%d %H:%M:%S}")
    result = await bot.r6cache.refresh_all(database.get_all_links())
    elapsed = time.monotonic() - started_at
    print(
        "Finished refreshing stats cache: "
        f"{result['accounts']} accounts, "
        f"{result['full_stats']} full stats, "
        f"{result['seasonal_stats']} seasonal stats, "
        f"{result['ban_status']} ban statuses, "
        f"{result['failed']} failed, "
        f"{result['rate_limited']} rate limited "
        f"in {elapsed:.1f}s"
    )
    return result


async def update_all_cache() -> dict[str, int]:
    global _cache_update_task, _cache_update_requested

    _cache_update_requested = True
    if _cache_update_task is not None and not _cache_update_task.done():
        return await asyncio.shield(_cache_update_task)

    async def refresh_until_current() -> dict[str, int]:
        global _cache_update_requested

        result = {
            "accounts": 0,
            "full_stats": 0,
            "seasonal_stats": 0,
            "ban_status": 0,
            "failed": 0,
            "rate_limited": 0,
        }
        while _cache_update_requested:
            _cache_update_requested = False
            result = await run_cache_update()
        return result

    task = asyncio.create_task(refresh_until_current())
    _cache_update_task = task
    try:
        return await asyncio.shield(task)
    finally:
        if _cache_update_task is task:
            _cache_update_task = None


def schedule_cache_update() -> asyncio.Task:
    task = asyncio.create_task(update_all_cache())

    def report_failure(completed: asyncio.Task) -> None:
        if completed.cancelled():
            return
        error = completed.exception()
        if error is not None:
            print(f"Background cache refresh failed: {error}")

    task.add_done_callback(report_failure)
    return task


bot.run_cache_update = update_all_cache
bot.schedule_cache_update = schedule_cache_update


async def sync_global_commands() -> None:
    global _commands_synced

    if _commands_synced:
        return
    if bot.user is None:
        print("Slash command sync delayed: bot user is not ready")
        return

    global_commands = [
        command
        for command in bot.pending_application_commands
        if command.guild_ids is None
    ]
    await bot.sync_commands(
        commands=global_commands,
        force=True,
        register_guild_commands=False,
    )
    print(f"Synced {len(global_commands)} global slash commands")

    removed_from = 0
    for guild in bot.guilds:
        try:
            existing = await bot.http.get_guild_commands(
                bot.user.id,
                guild.id,
            )
            if not existing:
                continue

            await bot.register_commands(
                commands=[],
                guild_id=guild.id,
                force=True,
            )
            removed_from += 1
            print(
                f"Removed {len(existing)} stale guild slash commands "
                f"from {guild.name} ({guild.id})"
            )
        except discord.Forbidden:
            print(
                f"Could not remove stale guild commands from "
                f"{guild.name} ({guild.id}): missing access"
            )
        except discord.HTTPException as error:
            print(
                f"Could not inspect guild commands for "
                f"{guild.name} ({guild.id}): {error}"
            )

    _commands_synced = True
    print(
        "Slash command migration complete: "
        f"global commands published, {removed_from} guild copies cleared"
    )


@bot.event
async def on_ready():
    await sync_global_commands()
    print(f"Logged in as {bot.user}")
    print(f"Guilds: {len(bot.guilds)}")
    print(f"Users: {len(set(bot.get_all_members()))}")
    await bot.change_presence(
        activity=discord.Game(name="/r6help | Nu med slash commands!")
    )
    if not update_roles.is_running():
        update_roles.start()


@tasks.loop(minutes=ROLE_UPDATE_INTERVAL_MINUTES)
async def update_roles():
    await update_all_roles()


@update_roles.before_loop
async def before_update_roles():
    await bot.wait_until_ready()


def load_extensions() -> None:
    for path in sorted(Path("cogs").glob("*.py")):
        bot.load_extension(f"cogs.{path.stem}")
        print(f"Loaded cogs.{path.stem}")
    print("Loaded slash commands for global Discord sync")


async def main():
    if not TOKEN:
        raise RuntimeError("DISCTOKEN is missing from .env")
    if not API_KEY:
        raise RuntimeError("APIKEY is missing from .env")

    recovery = database.initialize_database()
    if recovery is not None:
        print(
            "Recovered from a corrupt SQLite database: "
            f"{recovery.recovered_links} link(s) restored. "
            f"Damaged database preserved at {recovery.backup_path}"
        )
    sync_result = database.sync_users_json_to_database()
    if sync_result["sources"]:
        print(
            "Synced users.json to SQLite: "
            f"{sync_result['inserted']} inserted, "
            f"{sync_result['updated']} updated, "
            f"{sync_result['unchanged']} unchanged, "
            f"{sync_result['skipped']} skipped"
        )
    else:
        print(
            "No users.json found. Checked users.json and jsons/users.json."
        )
    load_extensions()
    try:
        await bot.start(TOKEN)
    finally:
        await bot.r6data.close()


if __name__ == "__main__":
    asyncio.run(main())
