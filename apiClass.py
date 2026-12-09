import asyncio
import json
import math
import os
import time
from datetime import datetime
from pathlib import Path

import aiohttp
from dotenv import load_dotenv


load_dotenv()


class R6DataError(Exception):
    pass


class R6RateLimitError(R6DataError):
    def __init__(
        self,
        retry_after: float,
        reason: str | None = None,
    ):
        self.retry_after = max(0.0, float(retry_after))
        self.reason = reason
        wait_seconds = max(1, math.ceil(self.retry_after))
        message = (
            f"R6Data rate limit active. Try again in "
            f"{wait_seconds} seconds."
        )
        if reason:
            message += f" Reason: {reason}."
        super().__init__(message)


class R6DataAPI:
    BASE_URL = "https://public-api.arenyze.com"
    V2_ENDPOINTS = {
        "accountInfo": "/r6/api/v2/profile",
        "stats": "/r6/api/v2/profile",
        "isBanned": "/r6/api/v2/profile",
        "seasonsStats": "/r6/api/v2/profile",
        "seasonalStats": "/r6/api/v2/profile",
        "fullStats": "/r6/api/v2/fullstats",
        "operatorStats": "/r6/api/v2/operators",
        "leaderboards": "/r6/api/v2/leaderboards",
    }
    COOLDOWN_PATH = (
        Path(__file__).resolve().parent
        / "databases"
        / "r6data_cooldown.json"
    )

    def __init__(self, api_key: str):
        if not api_key:
            raise ValueError("APIKEY is missing from .env")

        self.api_key = api_key
        self.session: aiohttp.ClientSession | None = None
        self._rate_lock = asyncio.Lock()
        self._next_request_at = 0.0
        self._blocked_until = 0.0
        self._blocked_reason: str | None = None
        self._minimum_interval = max(
            0.1,
            float(os.getenv("R6DATA_MIN_INTERVAL_SECONDS", "15")),
        )
        self._request_semaphore = asyncio.Semaphore(
            max(
                1,
                int(os.getenv("R6DATA_MAX_CONCURRENT_REQUESTS", "1")),
            )
        )
        self._load_persisted_block()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self.session = aiohttp.ClientSession(
                headers={
                    "api-key": self.api_key,
                    "Accept": "application/json",
                    "User-Agent": "R6 Discord Bot",
                },
                timeout=timeout,
            )
        return self.session

    async def close(self) -> None:
        if self.session is not None and not self.session.closed:
            await self.session.close()

    def _load_persisted_block(self) -> None:
        try:
            payload = json.loads(
                self.COOLDOWN_PATH.read_text(encoding="utf-8")
            )
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return

        if not isinstance(payload, dict):
            return

        try:
            blocked_until = float(payload.get("blocked_until", 0))
        except (TypeError, ValueError):
            return

        if blocked_until <= time.time():
            self._clear_persisted_block()
            return

        if blocked_until > self._blocked_until:
            self._blocked_until = blocked_until
            reason = payload.get("reason")
            self._blocked_reason = str(reason) if reason else None

    def _persist_block(self) -> None:
        self.COOLDOWN_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "blocked_until": self._blocked_until,
            "reason": self._blocked_reason,
        }
        temporary_path = self.COOLDOWN_PATH.with_suffix(".tmp")
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=True),
            encoding="utf-8",
        )
        temporary_path.replace(self.COOLDOWN_PATH)

    def _clear_persisted_block(self) -> None:
        self._blocked_until = 0.0
        self._blocked_reason = None
        try:
            self.COOLDOWN_PATH.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    @classmethod
    def _request_target_for(cls, request_type: str) -> str:
        path = cls.V2_ENDPOINTS.get(request_type, "/r6/api/v2/profile")
        return f"{cls.BASE_URL}{path}"

    async def _get_stats(
        self,
        request_type: str,
        username: str,
        platform: str = "uplay",
        **parameters,
    ) -> dict:
        query = {
            "type": request_type,
            "nameOnPlatform": username,
            "platformType": platform,
            **parameters,
        }

        async with self._request_semaphore:
            async with self._rate_lock:
                self._load_persisted_block()
                blocked_for = self._blocked_until - time.time()
                if blocked_for > 0:
                    raise R6RateLimitError(
                        blocked_for,
                        self._blocked_reason,
                    )
                if self._blocked_until:
                    self._clear_persisted_block()

                wait_for = self._next_request_at - time.monotonic()
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
                self._next_request_at = (
                    time.monotonic() + self._minimum_interval
                )

                session = await self._get_session()
                try:
                    async with session.get(
                        self._request_target_for(request_type),
                        params=query,
                    ) as response:
                        if response.status >= 400:
                            body = await response.text()
                            error_payload = self._parse_error_payload(body)
                            if response.status == 429:
                                retry_after = self._retry_after(
                                    response,
                                    error_payload,
                                )
                                reason = (
                                    error_payload.get("reason")
                                    if error_payload
                                    else None
                                )
                                blocked_until = time.time() + retry_after
                                if blocked_until >= self._blocked_until:
                                    self._blocked_until = blocked_until
                                    self._blocked_reason = reason
                                    self._persist_block()
                                raise R6RateLimitError(
                                    retry_after,
                                    reason,
                                )

                            if (
                                request_type == "isBanned"
                                and "forbidden" in body.casefold()
                            ):
                                raise R6DataError(
                                    "R6Data ban checks are not available "
                                    "for this API plan."
                                )

                            raise R6DataError(
                                f"R6Data returned HTTP {response.status}: "
                                f"{body[:500]}"
                            )
                        payload = await response.json(content_type=None)
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                ) as error:
                    raise R6DataError(
                        f"R6Data request failed: {error}"
                    ) from error

        if not isinstance(payload, dict):
            raise R6DataError("R6Data returned an invalid response.")

        error_message = payload.get("error") or payload.get("message")
        if payload.get("success") is False:
            raise R6DataError(
                str(error_message or "R6Data rejected the request.")
            )

        return payload

    @staticmethod
    def _parse_error_payload(body: str) -> dict:
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, TypeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _retry_after(
        response: aiohttp.ClientResponse,
        payload: dict,
    ) -> float:
        retry_after = payload.get("retryAfter")
        if retry_after is None:
            retry_after = response.headers.get("Retry-After", 60)
        try:
            return max(1.0, float(retry_after))
        except (TypeError, ValueError):
            return 60.0

    @staticmethod
    def _data(payload: dict):
        if not isinstance(payload, dict):
            return payload

        for key in ("data", "profile", "account", "accountInfo", "player"):
            value = payload.get(key)
            if isinstance(value, dict):
                return value
        return payload

    @staticmethod
    def _find_nested_value(payload, keys):
        if isinstance(payload, dict):
            for key in keys:
                if key in payload and payload[key] not in (None, ""):
                    return payload[key]
            for value in payload.values():
                found = R6DataAPI._find_nested_value(value, keys)
                if found is not None:
                    return found
        elif isinstance(payload, list):
            for item in payload:
                found = R6DataAPI._find_nested_value(item, keys)
                if found is not None:
                    return found
        return None

    async def get_full_stats(
        self,
        username: str,
        platform: str = "uplay",
    ) -> dict:
        return await self._get_stats(
            "fullStats",
            username,
            platform,
            modes="ranked",
        )

    async def get_seasonal_stats(
        self,
        username: str,
        platform: str = "uplay",
    ) -> dict:
        return await self._get_stats("seasonalStats", username, platform)

    async def get_ban_status(
        self,
        username: str,
        platform: str = "uplay",
    ) -> dict:
        return await self._get_stats("isBanned", username, platform)

    def parse_account(
        self,
        payload: dict,
        username: str,
        platform: str = "uplay",
    ) -> dict:
        data = self._data(payload)
        if not isinstance(data, dict):
            raise R6DataError(f"No Ubisoft account was found for {username}.")

        ubisoft_id = self._find_nested_value(
            data,
            (
                "platformUserId",
                "userId",
                "profileId",
                "ubisoftId",
                "id",
            ),
        )
        display_name = self._find_nested_value(
            data,
            (
                "platformUserHandle",
                "platformUserIdentifier",
                "username",
                "nameOnPlatform",
                "displayName",
                "name",
            ),
        )

        if not ubisoft_id:
            raise R6DataError(f"No Ubisoft account was found for {username}.")

        return {
            "ubisoft_id": str(ubisoft_id),
            "ubisoft_name": str(display_name or username),
            "platform": platform,
            "payload": payload,
        }

    async def resolve_account(
        self,
        username: str,
        platform: str = "uplay",
    ) -> dict:
        payload = await self.get_full_stats(username, platform)
        return self.parse_account(payload, username, platform)

    def parse_rank(self, payload: dict) -> dict:
        data = self._data(payload)
        if not isinstance(data, dict):
            return {
                "name": "Copper",
                "points": 0,
                "image_url": None,
            }

        history = data.get("history", {})
        entries = []
        if isinstance(history, dict):
            for key in ("data", "entries", "seasonHistory", "seasons"):
                value = history.get(key)
                if isinstance(value, list):
                    entries = value
                    break

        if not entries:
            rank_data = (
                data.get("rank")
                or data.get("currentRank")
                or data.get("seasonalRank")
                or {}
            )
            if isinstance(rank_data, dict):
                if "value" in rank_data or "points" in rank_data:
                    return {
                        "name": rank_data.get("name")
                        or rank_data.get("rank")
                        or "Copper",
                        "points": rank_data.get("points", rank_data.get("value", 0)),
                        "image_url": rank_data.get("imageUrl")
                        or rank_data.get("image_url"),
                    }

            return {
                "name": "Copper",
                "points": 0,
                "image_url": None,
            }

        latest = max(entries, key=self._rank_entry_sort_key)
        rank_stat = (
            latest[1]
            if isinstance(latest, (list, tuple)) and len(latest) > 1
            else {}
        )
        if isinstance(rank_stat, str):
            return {
                "name": rank_stat or "Copper",
                "points": 0,
                "image_url": None,
            }
        if not isinstance(rank_stat, dict):
            rank_stat = {}

        metadata = rank_stat.get("metadata") if isinstance(rank_stat, dict) else {}
        if not isinstance(metadata, dict):
            metadata = {}
        return {
            "name": (
                metadata.get("rank")
                or rank_stat.get("rank")
                or rank_stat.get("name")
                or "Copper"
            ),
            "points": rank_stat.get("value", rank_stat.get("points", 0)),
            "image_url": (
                metadata.get("imageUrl")
                or metadata.get("image_url")
                or rank_stat.get("imageUrl")
                or rank_stat.get("image_url")
            ),
        }

    async def get_rank(
        self,
        username: str,
        platform: str = "uplay",
    ) -> dict:
        payload = await self.get_seasonal_stats(username, platform)
        return self.parse_rank(payload)

    @staticmethod
    def _rank_entry_sort_key(entry: list) -> float:
        if entry:
            try:
                parsed = datetime.fromisoformat(
                    str(entry[0]).replace("Z", "+00:00")
                )
                return parsed.timestamp()
            except ValueError:
                pass
        return 0.0

    def parse_player_summary(
        self,
        payload: dict,
        username: str,
        platform: str = "uplay",
    ) -> dict:
        account = self.parse_account(payload, username, platform)
        data = self._data(payload)
        segments = data.get("segments") or []
        current_season = (data.get("metadata") or {}).get("currentSeason", 0)
        ranked_segments = [
            segment
            for segment in segments
            if segment.get("attributes", {}).get("gamemode") == "pvp_ranked"
        ]
        ranked = max(
            ranked_segments,
            key=lambda segment: segment.get("attributes", {}).get(
                "season",
                current_season,
            ),
            default={},
        )
        stats = ranked.get("stats") or {}

        def value(name: str, fallback=None):
            stat = stats.get(name)
            if isinstance(stat, dict):
                return stat.get("displayValue", stat.get("value", fallback))
            return stat if stat is not None else fallback

        def numeric_value(name: str, fallback=0):
            stat = stats.get(name)
            if isinstance(stat, dict):
                return stat.get("value", stat.get("displayValue", fallback))
            if isinstance(stat, (int, float)):
                return stat
            if isinstance(stat, str):
                try:
                    return float(stat)
                except ValueError:
                    return fallback
            return fallback

        kills = value("kills", 0)
        deaths = value("deaths", 0)
        wins = value("matchesWon", 0)
        losses = value("matchesLost", 0)
        kd = value("kdRatio")
        if kd is None and isinstance(kills, (int, float)) and deaths:
            kd = round(kills / deaths, 2)

        win_loss = value("winLossRatio")
        wins_value = numeric_value("matchesWon", 0)
        losses_value = numeric_value("matchesLost", 0)
        if win_loss is None and losses_value:
            win_loss = round(wins_value / losses_value, 2)

        operators = data.get("operators") or payload.get("operators") or []
        operator_kills = sum(
            int(operator.get("kills", 0) or 0) for operator in operators
        )
        operator_headshots = sum(
            int(operator.get("headshots", 0) or 0) for operator in operators
        )
        headshot_percentage = (
            f"{round(operator_headshots / operator_kills * 100, 2)}%"
            if operator_kills
            else "N/A"
        )

        return {
            **account,
            "matches": value("matchesPlayed", "N/A"),
            "wins": wins or "N/A",
            "losses": losses or "N/A",
            "kd": kd or "N/A",
            "win_loss": win_loss or "N/A",
            "headshot_percentage": headshot_percentage,
        }

    async def get_player_summary(
        self,
        username: str,
        platform: str = "uplay",
    ) -> dict:
        payload = await self.get_full_stats(username, platform)
        return self.parse_player_summary(payload, username, platform)

    def parse_ban(self, payload: dict) -> dict | None:
        data = self._data(payload)

        if isinstance(data, bool):
            if not data:
                return None
            return {"active": True, "reason": "No reason provided"}
        if not isinstance(data, dict):
            return None

        alerts = [
            alert
            for alert in (data.get("banAlerts") or [])
            if isinstance(alert, dict)
        ]
        has_ban = bool(
            data.get("isBanned")
            or data.get("banned")
            or data.get("active")
            or alerts
        )
        if not has_ban:
            return None

        active = bool(
            data.get("isBanned")
            or data.get("banned")
            or data.get("active")
        )
        reversal_states = [
            alert["banReversed"]
            for alert in alerts
            if "banReversed" in alert
        ]
        if reversal_states:
            active = any(not bool(reversed_) for reversed_ in reversal_states)

        relevant_alerts = (
            [
                alert
                for alert in alerts
                if not bool(alert.get("banReversed", False))
            ]
            if active
            else alerts
        )
        latest_alert = max(
            relevant_alerts,
            key=lambda alert: str(alert.get("banDate") or ""),
            default={},
        )
        reason = latest_alert.get("reasonName") or latest_alert.get("reason")
        return {
            "active": active,
            "reason": (
                reason
                or data.get("reason")
                or data.get("banReason")
                or "No reason provided"
            ),
        }

    async def get_ban(
        self,
        username: str,
        platform: str = "uplay",
    ) -> dict | None:
        payload = await self.get_ban_status(username, platform)
        return self.parse_ban(payload)


r6api = R6DataAPI
