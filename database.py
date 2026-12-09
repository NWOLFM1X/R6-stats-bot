import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = BASE_DIR / "databases" / "links.db"
USERS_JSON_PATHS = (
    BASE_DIR / "users.json",
    BASE_DIR / "jsons" / "users.json",
)
_MISSING = object()
FREE_LINKED_USER_LIMIT = 10
PREMIUM_LINKED_USER_LIMIT = 100
PREMIUM_ACTIVE_STATUSES = {"active", "trialing", "manual"}


class LinkAlreadyExistsError(Exception):
    pass


class UbisoftAccountAlreadyLinkedError(Exception):
    pass


class _DatabaseCorruptionError(sqlite3.DatabaseError):
    pass


@dataclass(frozen=True)
class DatabaseRecovery:
    backup_path: Path
    recovered_links: int


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


@contextmanager
def _connection() -> Iterator[sqlite3.Connection]:
    connection = _connect()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row else None


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS linked_users (
            discord_id INTEGER PRIMARY KEY,
            discord_name TEXT NOT NULL,
            ubisoft_id TEXT NOT NULL UNIQUE,
            ubisoft_name TEXT NOT NULL,
            platform TEXT NOT NULL DEFAULT 'uplay',
            linked_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_linked_users_ubisoft_name
        ON linked_users (ubisoft_name)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS r6_stats_cache (
            ubisoft_id TEXT PRIMARY KEY,
            ubisoft_name TEXT NOT NULL,
            platform TEXT NOT NULL,
            full_stats_json TEXT,
            seasonal_stats_json TEXT,
            ban_status_json TEXT,
            full_stats_refreshed_at TEXT,
            seasonal_stats_refreshed_at TEXT,
            ban_status_refreshed_at TEXT,
            refreshed_at TEXT NOT NULL
        )
        """
    )
    _ensure_cache_timestamp_columns(connection)
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_r6_stats_cache_ubisoft_name
        ON r6_stats_cache (ubisoft_name)
        """
    )
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id INTEGER PRIMARY KEY,
            guild_name TEXT,
            rank_roles_enabled INTEGER NOT NULL DEFAULT 1,
            nickname_sync_enabled INTEGER NOT NULL DEFAULT 1,
            leaderboard_enabled INTEGER NOT NULL DEFAULT 1,
            ban_check_role_id INTEGER,
            linked_user_limit INTEGER NOT NULL DEFAULT {FREE_LINKED_USER_LIMIT},
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS premium_subscriptions (
            guild_id INTEGER PRIMARY KEY,
            guild_name TEXT,
            provider TEXT NOT NULL DEFAULT 'manual',
            status TEXT NOT NULL,
            stripe_customer_id TEXT,
            stripe_subscription_id TEXT,
            stripe_checkout_session_id TEXT,
            current_period_end TEXT,
            linked_user_limit INTEGER NOT NULL DEFAULT {PREMIUM_LINKED_USER_LIMIT},
            updated_by INTEGER,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_premium_subscriptions_status
        ON premium_subscriptions (status)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_moderators (
            discord_id INTEGER PRIMARY KEY,
            discord_name TEXT NOT NULL,
            added_by INTEGER NOT NULL,
            added_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL,
            reporter_name TEXT NOT NULL,
            guild_id INTEGER,
            guild_name TEXT,
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_bot_tickets_status
        ON bot_tickets (status, created_at)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS dashboard_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id INTEGER,
            actor_name TEXT,
            action TEXT NOT NULL,
            target_type TEXT,
            target_id TEXT,
            details TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dashboard_audit_log_created_at
        ON dashboard_audit_log (created_at)
        """
    )


def _ensure_cache_timestamp_columns(
    connection: sqlite3.Connection,
) -> None:
    columns = {
        row["name"]
        for row in connection.execute(
            "PRAGMA table_info(r6_stats_cache)"
        ).fetchall()
    }
    for column in (
        "full_stats_refreshed_at",
        "seasonal_stats_refreshed_at",
        "ban_status_refreshed_at",
    ):
        if column not in columns:
            connection.execute(
                f"ALTER TABLE r6_stats_cache ADD COLUMN {column} TEXT"
            )

    connection.execute(
        """
        UPDATE r6_stats_cache
        SET full_stats_refreshed_at = refreshed_at
        WHERE full_stats_json IS NOT NULL
          AND full_stats_refreshed_at IS NULL
        """
    )
    connection.execute(
        """
        UPDATE r6_stats_cache
        SET seasonal_stats_refreshed_at = refreshed_at
        WHERE seasonal_stats_json IS NOT NULL
          AND seasonal_stats_refreshed_at IS NULL
        """
    )
    connection.execute(
        """
        UPDATE r6_stats_cache
        SET ban_status_refreshed_at = refreshed_at
        WHERE ban_status_json IS NOT NULL
          AND ban_status_refreshed_at IS NULL
        """
    )


def _check_database(connection: sqlite3.Connection) -> None:
    result = connection.execute("PRAGMA quick_check(1)").fetchone()
    if result is not None and result[0] != "ok":
        raise _DatabaseCorruptionError(
            f"SQLite integrity check failed: {result[0]}"
        )


def _is_corruption_error(error: sqlite3.DatabaseError) -> bool:
    error_code = getattr(error, "sqlite_errorcode", None)
    corruption_codes = {
        code
        for code in (
            getattr(sqlite3, "SQLITE_CORRUPT", None),
            getattr(sqlite3, "SQLITE_NOTADB", None),
        )
        if code is not None
    }
    if isinstance(error, _DatabaseCorruptionError):
        return True
    if error_code is not None and error_code in corruption_codes:
        return True

    message = str(error).lower()
    return any(
        text in message
        for text in (
            "database disk image is malformed",
            "file is not a database",
            "database corruption",
        )
    )


def _read_recoverable_links() -> list[tuple]:
    if not DATABASE_PATH.exists():
        return []

    connection = None
    recovered = []
    try:
        connection = sqlite3.connect(
            f"{DATABASE_PATH.resolve().as_uri()}?mode=ro",
            uri=True,
        )
        cursor = connection.execute(
            """
            SELECT discord_id,
                   discord_name,
                   ubisoft_id,
                   ubisoft_name,
                   platform,
                   linked_at,
                   updated_at
            FROM linked_users
            """
        )
        while True:
            try:
                row = cursor.fetchone()
            except sqlite3.DatabaseError:
                break
            if row is None:
                break
            recovered.append(tuple(row))
    except sqlite3.DatabaseError:
        pass
    finally:
        if connection is not None:
            connection.close()
    return recovered


def _quarantine_database() -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = DATABASE_PATH.with_name(
        f"{DATABASE_PATH.stem}.corrupt-{timestamp}{DATABASE_PATH.suffix}"
    )
    shutil.move(DATABASE_PATH, backup_path)

    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{DATABASE_PATH}{suffix}")
        if sidecar.exists():
            shutil.move(sidecar, Path(f"{backup_path}{suffix}"))
    return backup_path


def _restore_links(links: list[tuple]) -> int:
    if not links:
        return 0

    with _connection() as connection:
        before = connection.total_changes
        connection.executemany(
            """
            INSERT OR IGNORE INTO linked_users (
                discord_id,
                discord_name,
                ubisoft_id,
                ubisoft_name,
                platform,
                linked_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            links,
        )
        return connection.total_changes - before


def initialize_database() -> DatabaseRecovery | None:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _connection() as connection:
            _check_database(connection)
            _create_schema(connection)
        return None
    except sqlite3.DatabaseError as error:
        if not DATABASE_PATH.exists() or not _is_corruption_error(error):
            raise

    recoverable_links = _read_recoverable_links()
    backup_path = _quarantine_database()
    with _connection() as connection:
        _create_schema(connection)
    recovered_links = _restore_links(recoverable_links)
    return DatabaseRecovery(backup_path, recovered_links)


def _load_users_json(path: Path) -> dict:
    try:
        links = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}

    return links if isinstance(links, dict) else {}


def sync_users_json_to_database() -> dict[str, int | list[str]]:
    source_paths = [path for path in USERS_JSON_PATHS if path.exists()]
    result: dict[str, int | list[str]] = {
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped": 0,
        "sources": [str(path) for path in source_paths],
    }
    if not source_paths:
        return result

    now = datetime.now(timezone.utc).isoformat()
    with _connection() as connection:
        for source_path in source_paths:
            for raw_discord_id, data in _load_users_json(source_path).items():
                if not isinstance(data, dict):
                    result["skipped"] += 1
                    continue

                try:
                    discord_id = int(raw_discord_id)
                except (TypeError, ValueError):
                    result["skipped"] += 1
                    continue

                raw_ubisoft_id = data.get("ubiId") or data.get("ubisoft_id")
                if not raw_ubisoft_id:
                    result["skipped"] += 1
                    continue

                ubisoft_id = str(raw_ubisoft_id)
                ubisoft_name = str(
                    data.get("ubiName")
                    or data.get("ubisoft_name")
                    or ubisoft_id
                )
                discord_name = str(
                    data.get("discordName")
                    or data.get("discord_name")
                    or discord_id
                )
                platform = str(data.get("platform") or "uplay")

                existing = connection.execute(
                    "SELECT * FROM linked_users WHERE discord_id = ?",
                    (discord_id,),
                ).fetchone()
                ubisoft_owner = connection.execute(
                    """
                    SELECT discord_id
                    FROM linked_users
                    WHERE ubisoft_id = ?
                    """,
                    (ubisoft_id,),
                ).fetchone()

                if (
                    ubisoft_owner is not None
                    and ubisoft_owner["discord_id"] != discord_id
                ):
                    result["skipped"] += 1
                    continue

                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO linked_users (
                            discord_id,
                            discord_name,
                            ubisoft_id,
                            ubisoft_name,
                            platform,
                            linked_at,
                            updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            discord_id,
                            discord_name,
                            ubisoft_id,
                            ubisoft_name,
                            platform,
                            now,
                            now,
                        ),
                    )
                    result["inserted"] += 1
                    continue

                changed = any(
                    (
                        existing["discord_name"] != discord_name,
                        existing["ubisoft_id"] != ubisoft_id,
                        existing["ubisoft_name"] != ubisoft_name,
                        existing["platform"] != platform,
                    )
                )
                if not changed:
                    result["unchanged"] += 1
                    continue

                connection.execute(
                    """
                    UPDATE linked_users
                    SET discord_name = ?,
                        ubisoft_id = ?,
                        ubisoft_name = ?,
                        platform = ?,
                        updated_at = ?
                    WHERE discord_id = ?
                    """,
                    (
                        discord_name,
                        ubisoft_id,
                        ubisoft_name,
                        platform,
                        now,
                        discord_id,
                    ),
                )
                result["updated"] += 1

    return result


def create_link(
    discord_id: int,
    discord_name: str,
    ubisoft_id: str,
    ubisoft_name: str,
    platform: str = "uplay",
) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    try:
        with _connection() as connection:
            connection.execute(
                """
                INSERT INTO linked_users (
                    discord_id,
                    discord_name,
                    ubisoft_id,
                    ubisoft_name,
                    platform,
                    linked_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    discord_id,
                    discord_name,
                    ubisoft_id,
                    ubisoft_name,
                    platform,
                    now,
                    now,
                ),
            )
    except sqlite3.IntegrityError as error:
        if get_link(discord_id):
            raise LinkAlreadyExistsError from error
        raise UbisoftAccountAlreadyLinkedError from error

    return get_link(discord_id)


def get_link(discord_id: int) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            "SELECT * FROM linked_users WHERE discord_id = ?",
            (discord_id,),
        ).fetchone()
    return dict(row) if row else None


def get_link_by_ubisoft_name(
    ubisoft_name: str,
    platform: str = "uplay",
) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            """
            SELECT *
            FROM linked_users
            WHERE ubisoft_name = ? COLLATE NOCASE
              AND platform = ?
            LIMIT 1
            """,
            (ubisoft_name, platform),
        ).fetchone()
    return dict(row) if row else None


def get_all_links() -> list[dict]:
    with _connection() as connection:
        rows = connection.execute(
            "SELECT * FROM linked_users ORDER BY linked_at"
        ).fetchall()
    return [dict(row) for row in rows]


def delete_link(discord_id: int) -> dict | None:
    link = get_link(discord_id)
    if link is None:
        return None

    with _connection() as connection:
        connection.execute(
            "DELETE FROM linked_users WHERE discord_id = ?",
            (discord_id,),
        )
        connection.execute(
            "DELETE FROM r6_stats_cache WHERE ubisoft_id = ?",
            (link["ubisoft_id"],),
        )
    return link


def update_link_identity(
    discord_id: int,
    discord_name: str,
    ubisoft_name: str,
) -> None:
    with _connection() as connection:
        connection.execute(
            """
            UPDATE linked_users
            SET discord_name = ?, ubisoft_name = ?, updated_at = ?
            WHERE discord_id = ?
            """,
            (
                discord_name,
                ubisoft_name,
                datetime.now(timezone.utc).isoformat(),
                discord_id,
            ),
        )


def _ensure_guild_settings_row(
    connection: sqlite3.Connection,
    guild_id: int,
    guild_name: str | None = None,
) -> sqlite3.Row:
    now = _utcnow()
    connection.execute(
        """
        INSERT OR IGNORE INTO guild_settings (
            guild_id,
            guild_name,
            rank_roles_enabled,
            nickname_sync_enabled,
            leaderboard_enabled,
            linked_user_limit,
            created_at,
            updated_at
        ) VALUES (?, ?, 1, 1, 1, ?, ?, ?)
        """,
        (
            guild_id,
            guild_name,
            FREE_LINKED_USER_LIMIT,
            now,
            now,
        ),
    )
    if guild_name:
        connection.execute(
            """
            UPDATE guild_settings
            SET guild_name = ?, updated_at = ?
            WHERE guild_id = ?
              AND (guild_name IS NULL OR guild_name != ?)
            """,
            (guild_name, now, guild_id, guild_name),
        )

    return connection.execute(
        "SELECT * FROM guild_settings WHERE guild_id = ?",
        (guild_id,),
    ).fetchone()


def _premium_active(subscription: dict | sqlite3.Row | None) -> bool:
    if subscription is None:
        return False

    status = str(subscription["status"]).casefold()
    if status not in PREMIUM_ACTIVE_STATUSES:
        return False
    if status == "manual":
        return True

    current_period_end = subscription["current_period_end"]
    if not current_period_end:
        return True

    try:
        expires_at = datetime.fromisoformat(current_period_end)
    except ValueError:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at >= datetime.now(timezone.utc)


def _attach_premium_fields(
    settings: dict,
    subscription: dict | sqlite3.Row | None,
) -> dict:
    subscription_dict = _row_to_dict(subscription)
    settings["premium"] = subscription_dict
    settings["is_premium"] = _premium_active(subscription)
    settings["effective_linked_user_limit"] = (
        int(subscription["linked_user_limit"])
        if settings["is_premium"] and subscription is not None
        else int(settings["linked_user_limit"])
    )
    return settings


def get_guild_settings(
    guild_id: int,
    guild_name: str | None = None,
) -> dict:
    with _connection() as connection:
        row = _ensure_guild_settings_row(connection, guild_id, guild_name)
        subscription = connection.execute(
            """
            SELECT *
            FROM premium_subscriptions
            WHERE guild_id = ?
            """,
            (guild_id,),
        ).fetchone()
    return _attach_premium_fields(dict(row), subscription)


def update_guild_settings(
    guild_id: int,
    *,
    guild_name: str | None = None,
    rank_roles_enabled: bool | None = None,
    nickname_sync_enabled: bool | None = None,
    leaderboard_enabled: bool | None = None,
    ban_check_role_id: int | None | object = _MISSING,
    linked_user_limit: int | None = None,
) -> dict:
    fields = []
    params = []
    if rank_roles_enabled is not None:
        fields.append("rank_roles_enabled = ?")
        params.append(1 if rank_roles_enabled else 0)
    if nickname_sync_enabled is not None:
        fields.append("nickname_sync_enabled = ?")
        params.append(1 if nickname_sync_enabled else 0)
    if leaderboard_enabled is not None:
        fields.append("leaderboard_enabled = ?")
        params.append(1 if leaderboard_enabled else 0)
    if ban_check_role_id is not _MISSING:
        fields.append("ban_check_role_id = ?")
        params.append(ban_check_role_id)
    if linked_user_limit is not None:
        fields.append("linked_user_limit = ?")
        params.append(max(1, int(linked_user_limit)))

    if fields:
        fields.append("updated_at = ?")
        params.append(_utcnow())
        params.append(guild_id)

    with _connection() as connection:
        _ensure_guild_settings_row(connection, guild_id, guild_name)
        if fields:
            connection.execute(
                f"""
                UPDATE guild_settings
                SET {", ".join(fields)}
                WHERE guild_id = ?
                """,
                params,
            )

    return get_guild_settings(guild_id, guild_name)


def get_all_guild_settings() -> list[dict]:
    with _connection() as connection:
        rows = connection.execute(
            "SELECT * FROM guild_settings ORDER BY guild_name, guild_id"
        ).fetchall()
        subscriptions = {
            row["guild_id"]: row
            for row in connection.execute(
                "SELECT * FROM premium_subscriptions"
            ).fetchall()
        }
    return [
        _attach_premium_fields(dict(row), subscriptions.get(row["guild_id"]))
        for row in rows
    ]


def get_guild_link_limit(
    guild_id: int,
    guild_name: str | None = None,
) -> int:
    settings = get_guild_settings(guild_id, guild_name)
    return int(settings["effective_linked_user_limit"])


def is_guild_premium(guild_id: int) -> bool:
    return bool(get_guild_settings(guild_id)["is_premium"])


def set_premium_subscription(
    guild_id: int,
    *,
    guild_name: str | None = None,
    provider: str = "manual",
    status: str = "manual",
    stripe_customer_id: str | None = None,
    stripe_subscription_id: str | None = None,
    stripe_checkout_session_id: str | None = None,
    current_period_end: str | None = None,
    linked_user_limit: int = PREMIUM_LINKED_USER_LIMIT,
    updated_by: int | None = None,
) -> dict:
    now = _utcnow()
    with _connection() as connection:
        _ensure_guild_settings_row(connection, guild_id, guild_name)
        connection.execute(
            """
            INSERT INTO premium_subscriptions (
                guild_id,
                guild_name,
                provider,
                status,
                stripe_customer_id,
                stripe_subscription_id,
                stripe_checkout_session_id,
                current_period_end,
                linked_user_limit,
                updated_by,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                guild_name = COALESCE(
                    excluded.guild_name,
                    premium_subscriptions.guild_name
                ),
                provider = excluded.provider,
                status = excluded.status,
                stripe_customer_id = COALESCE(
                    excluded.stripe_customer_id,
                    premium_subscriptions.stripe_customer_id
                ),
                stripe_subscription_id = COALESCE(
                    excluded.stripe_subscription_id,
                    premium_subscriptions.stripe_subscription_id
                ),
                stripe_checkout_session_id = COALESCE(
                    excluded.stripe_checkout_session_id,
                    premium_subscriptions.stripe_checkout_session_id
                ),
                current_period_end = excluded.current_period_end,
                linked_user_limit = excluded.linked_user_limit,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (
                guild_id,
                guild_name,
                provider,
                status,
                stripe_customer_id,
                stripe_subscription_id,
                stripe_checkout_session_id,
                current_period_end,
                max(1, int(linked_user_limit)),
                updated_by,
                now,
            ),
        )

    subscription = get_premium_subscription(guild_id)
    return subscription if subscription is not None else {}


def record_stripe_checkout_session(
    guild_id: int,
    *,
    guild_name: str | None,
    checkout_session_id: str,
    updated_by: int | None,
) -> dict:
    return set_premium_subscription(
        guild_id,
        guild_name=guild_name,
        provider="stripe",
        status="checkout_pending",
        stripe_checkout_session_id=checkout_session_id,
        updated_by=updated_by,
    )


def get_premium_subscription(guild_id: int) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            """
            SELECT *
            FROM premium_subscriptions
            WHERE guild_id = ?
            """,
            (guild_id,),
        ).fetchone()
    subscription = _row_to_dict(row)
    if subscription is not None:
        subscription["is_active"] = _premium_active(subscription)
    return subscription


def get_premium_subscriptions() -> list[dict]:
    with _connection() as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM premium_subscriptions
            ORDER BY updated_at DESC
            """
        ).fetchall()
    subscriptions = [dict(row) for row in rows]
    for subscription in subscriptions:
        subscription["is_active"] = _premium_active(subscription)
    return subscriptions


def set_manual_premium(
    guild_id: int,
    *,
    guild_name: str | None = None,
    enabled: bool,
    updated_by: int | None = None,
) -> dict:
    return set_premium_subscription(
        guild_id,
        guild_name=guild_name,
        provider="manual",
        status="manual" if enabled else "canceled",
        updated_by=updated_by,
    )


def add_bot_moderator(
    discord_id: int,
    discord_name: str,
    added_by: int,
) -> dict:
    now = _utcnow()
    with _connection() as connection:
        connection.execute(
            """
            INSERT INTO bot_moderators (
                discord_id,
                discord_name,
                added_by,
                added_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(discord_id) DO UPDATE SET
                discord_name = excluded.discord_name,
                added_by = excluded.added_by,
                updated_at = excluded.updated_at
            """,
            (discord_id, discord_name, added_by, now, now),
        )
    moderator = get_bot_moderator(discord_id)
    return moderator if moderator is not None else {}


def get_bot_moderator(discord_id: int) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            "SELECT * FROM bot_moderators WHERE discord_id = ?",
            (discord_id,),
        ).fetchone()
    return _row_to_dict(row)


def is_bot_moderator(discord_id: int) -> bool:
    return get_bot_moderator(discord_id) is not None


def get_bot_moderators() -> list[dict]:
    with _connection() as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM bot_moderators
            ORDER BY discord_name COLLATE NOCASE
            """
        ).fetchall()
    return [dict(row) for row in rows]


def remove_bot_moderator(discord_id: int) -> bool:
    with _connection() as connection:
        cursor = connection.execute(
            "DELETE FROM bot_moderators WHERE discord_id = ?",
            (discord_id,),
        )
    return cursor.rowcount > 0


def create_ticket(
    *,
    reporter_id: int,
    reporter_name: str,
    message: str,
    guild_id: int | None = None,
    guild_name: str | None = None,
) -> dict:
    now = _utcnow()
    with _connection() as connection:
        cursor = connection.execute(
            """
            INSERT INTO bot_tickets (
                reporter_id,
                reporter_name,
                guild_id,
                guild_name,
                message,
                status,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                reporter_id,
                reporter_name,
                guild_id,
                guild_name,
                message,
                now,
                now,
            ),
        )
        ticket_id = cursor.lastrowid
    ticket = get_ticket(ticket_id)
    return ticket if ticket is not None else {}


def get_ticket(ticket_id: int) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            "SELECT * FROM bot_tickets WHERE id = ?",
            (ticket_id,),
        ).fetchone()
    return _row_to_dict(row)


def get_tickets(
    status: str | None = None,
    *,
    limit: int = 100,
) -> list[dict]:
    limit = max(1, min(500, int(limit)))
    params: list[object] = []
    where = ""
    if status and status != "all":
        where = "WHERE status = ?"
        params.append(status)
    params.append(limit)

    with _connection() as connection:
        rows = connection.execute(
            f"""
            SELECT *
            FROM bot_tickets
            {where}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def update_ticket_status(ticket_id: int, status: str) -> dict | None:
    now = _utcnow()
    with _connection() as connection:
        connection.execute(
            """
            UPDATE bot_tickets
            SET status = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, now, ticket_id),
        )
    return get_ticket(ticket_id)


def get_ticket_counts() -> dict[str, int]:
    with _connection() as connection:
        rows = connection.execute(
            """
            SELECT status, COUNT(*) AS count
            FROM bot_tickets
            GROUP BY status
            """
        ).fetchall()
    counts = {row["status"]: int(row["count"]) for row in rows}
    counts["all"] = sum(counts.values())
    return counts


def log_dashboard_action(
    *,
    actor_id: int | None,
    actor_name: str | None,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    details: str | dict | None = None,
) -> None:
    if isinstance(details, dict):
        details = json.dumps(
            details,
            ensure_ascii=True,
            separators=(",", ":"),
        )

    with _connection() as connection:
        connection.execute(
            """
            INSERT INTO dashboard_audit_log (
                actor_id,
                actor_name,
                action,
                target_type,
                target_id,
                details,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                actor_id,
                actor_name,
                action,
                target_type,
                target_id,
                details,
                _utcnow(),
            ),
        )


def get_dashboard_audit_log(limit: int = 50) -> list[dict]:
    limit = max(1, min(200, int(limit)))
    with _connection() as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM dashboard_audit_log
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def _decode_cache_payload(value: str | None):
    if value is None:
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None


def _encode_cache_payload(value) -> str | None:
    if value is None:
        return None
    return json.dumps(
        value,
        ensure_ascii=True,
        separators=(",", ":"),
    )


def _cache_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "ubisoft_id": row["ubisoft_id"],
        "ubisoft_name": row["ubisoft_name"],
        "platform": row["platform"],
        "full_stats": _decode_cache_payload(row["full_stats_json"]),
        "seasonal_stats": _decode_cache_payload(
            row["seasonal_stats_json"]
        ),
        "ban_status": _decode_cache_payload(row["ban_status_json"]),
        "full_stats_refreshed_at": row["full_stats_refreshed_at"],
        "seasonal_stats_refreshed_at": row["seasonal_stats_refreshed_at"],
        "ban_status_refreshed_at": row["ban_status_refreshed_at"],
        "refreshed_at": row["refreshed_at"],
    }


def get_stats_cache(ubisoft_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            "SELECT * FROM r6_stats_cache WHERE ubisoft_id = ?",
            (ubisoft_id,),
        ).fetchone()
    return _cache_row_to_dict(row) if row else None


def get_stats_cache_by_name(
    ubisoft_name: str,
    platform: str = "uplay",
) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            """
            SELECT *
            FROM r6_stats_cache
            WHERE ubisoft_name = ? COLLATE NOCASE
              AND platform = ?
            ORDER BY refreshed_at DESC
            LIMIT 1
            """,
            (ubisoft_name, platform),
        ).fetchone()
    return _cache_row_to_dict(row) if row else None


def get_all_stats_cache() -> list[dict]:
    with _connection() as connection:
        rows = connection.execute(
            "SELECT * FROM r6_stats_cache ORDER BY ubisoft_name"
        ).fetchall()
    return [_cache_row_to_dict(row) for row in rows]


def replace_stats_cache(entries: list[dict]) -> None:
    refreshed_at = datetime.now(timezone.utc).isoformat()
    rows = [
        (
            entry["ubisoft_id"],
            entry["ubisoft_name"],
            entry["platform"],
            _encode_cache_payload(entry.get("full_stats")),
            _encode_cache_payload(entry.get("seasonal_stats")),
            _encode_cache_payload(entry.get("ban_status")),
            entry.get("full_stats_refreshed_at")
            or (
                entry.get("refreshed_at")
                if entry.get("full_stats") is not None
                else None
            ),
            entry.get("seasonal_stats_refreshed_at")
            or (
                entry.get("refreshed_at")
                if entry.get("seasonal_stats") is not None
                else None
            ),
            entry.get("ban_status_refreshed_at")
            or (
                entry.get("refreshed_at")
                if entry.get("ban_status") is not None
                else None
            ),
            entry.get("refreshed_at") or refreshed_at,
        )
        for entry in entries
    ]

    with _connection() as connection:
        connection.execute("DELETE FROM r6_stats_cache")
        if rows:
            connection.executemany(
                """
                INSERT INTO r6_stats_cache (
                    ubisoft_id,
                    ubisoft_name,
                    platform,
                    full_stats_json,
                    seasonal_stats_json,
                    ban_status_json,
                    full_stats_refreshed_at,
                    seasonal_stats_refreshed_at,
                    ban_status_refreshed_at,
                    refreshed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )


def update_stats_cache(
    ubisoft_id: str,
    ubisoft_name: str,
    platform: str,
    *,
    full_stats=_MISSING,
    seasonal_stats=_MISSING,
    ban_status=_MISSING,
) -> dict:
    with _connection() as connection:
        row = connection.execute(
            "SELECT * FROM r6_stats_cache WHERE ubisoft_id = ?",
            (ubisoft_id,),
        ).fetchone()
        existing = _cache_row_to_dict(row) if row else {}

        payloads = {
            "full_stats": (
                existing.get("full_stats")
                if full_stats is _MISSING
                else full_stats
            ),
            "seasonal_stats": (
                existing.get("seasonal_stats")
                if seasonal_stats is _MISSING
                else seasonal_stats
            ),
            "ban_status": (
                existing.get("ban_status")
                if ban_status is _MISSING
                else ban_status
            ),
        }
        refreshed_at = datetime.now(timezone.utc).isoformat()
        full_stats_refreshed_at = existing.get("full_stats_refreshed_at")
        seasonal_stats_refreshed_at = existing.get(
            "seasonal_stats_refreshed_at"
        )
        ban_status_refreshed_at = existing.get("ban_status_refreshed_at")

        if full_stats is not _MISSING:
            full_stats_refreshed_at = (
                refreshed_at if full_stats is not None else None
            )
        if seasonal_stats is not _MISSING:
            seasonal_stats_refreshed_at = (
                refreshed_at if seasonal_stats is not None else None
            )
        if ban_status is not _MISSING:
            ban_status_refreshed_at = (
                refreshed_at if ban_status is not None else None
            )

        connection.execute(
            """
            INSERT INTO r6_stats_cache (
                ubisoft_id,
                ubisoft_name,
                platform,
                full_stats_json,
                seasonal_stats_json,
                ban_status_json,
                full_stats_refreshed_at,
                seasonal_stats_refreshed_at,
                ban_status_refreshed_at,
                refreshed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ubisoft_id) DO UPDATE SET
                ubisoft_name = excluded.ubisoft_name,
                platform = excluded.platform,
                full_stats_json = excluded.full_stats_json,
                seasonal_stats_json = excluded.seasonal_stats_json,
                ban_status_json = excluded.ban_status_json,
                full_stats_refreshed_at = excluded.full_stats_refreshed_at,
                seasonal_stats_refreshed_at = excluded.seasonal_stats_refreshed_at,
                ban_status_refreshed_at = excluded.ban_status_refreshed_at,
                refreshed_at = excluded.refreshed_at
            """,
            (
                ubisoft_id,
                ubisoft_name,
                platform,
                _encode_cache_payload(payloads["full_stats"]),
                _encode_cache_payload(payloads["seasonal_stats"]),
                _encode_cache_payload(payloads["ban_status"]),
                full_stats_refreshed_at,
                seasonal_stats_refreshed_at,
                ban_status_refreshed_at,
                refreshed_at,
            ),
        )

    return get_stats_cache(ubisoft_id)
