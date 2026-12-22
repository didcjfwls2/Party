"""공식 Lostark Open API. 캐릭터명 기반의 조회이며 STOVE 소유권을 인증하지 않는다."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import quote

import aiohttp
from raid import DPS, JOBS, SUP, UserError, character_name

ORIGIN = "https://developer-lostark.game.onstove.com"
KEY_SITE = ORIGIN + "/getting-started/"
KEY_HELP = "운영자가 로스트아크 API 키를 설정한 후 사용할 수 있어요."
UNAVAILABLE = "로스트아크 API에 연결할 수 없어요. 잠시 후 다시 시도해 주세요. 신청은 바뀌지 않았어요."
INVALID = "로스트아크 응답을 확인하지 못했어요. 잠시 후 다시 시도해 주세요."
MISSING = "캐릭터가 조회되지 않아요. 게임 닉네임과 점검 여부를 확인해 주세요."


def clean_key(raw: str) -> str:
    raw = re.sub(r"(?i)^bearer\s+", "", raw.strip()).strip()
    if not raw:
        return ""
    if len(raw) > 8000 or not re.fullmatch(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", raw):
        raise UserError("로스트아크 개발자 포털의 MY CLIENTS에서 JWT 키 전체를 복사해 주세요.")
    return raw


def numeric(value) -> Decimal | None:
    """쉼표와 소수점이 있는 응답도 읽는다. null과 잘못된 값은 0으로 만들지 않는다."""
    if not isinstance(value, (str, int, float, Decimal)):
        return None
    raw = str(value).strip()
    if len(raw) > 32 or not re.fullmatch(
        r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})(?:\.[0-9]+)?", raw
    ):
        return None
    return Decimal(raw.replace(",", ""))


@dataclass(frozen=True)
class Character:
    name: str
    job: str
    server: str
    level: Decimal | None

    @property
    def role(self):
        return SUP if self.job in JOBS[SUP] else DPS


@dataclass(frozen=True)
class Profile:
    character: Character
    power: int | None


def parse_character(row) -> Character:
    if not isinstance(row, dict):
        raise UserError(INVALID)
    name = character_name(row.get("CharacterName", ""))
    job = row.get("CharacterClassName")
    server = row.get("ServerName") or ""
    if not isinstance(job, str) or not re.fullmatch(r"[가-힣a-zA-Z0-9]{1,24}", job):
        raise UserError(INVALID)
    if not isinstance(server, str) or not re.fullmatch(r"[가-힣a-zA-Z0-9]{0,24}", server):
        raise UserError(INVALID)
    return Character(name, job, server, numeric(row.get("ItemAvgLevel")))


def parse_roster(data, anchor):
    if data is None or data == []:
        raise UserError(MISSING)
    if not isinstance(data, list):
        raise UserError(INVALID)
    members = {}
    for row in data:
        try:
            char = parse_character(row)
        except UserError:
            continue
        members[char.name.casefold()] = char
    if anchor.casefold() not in members:
        raise UserError("입력한 캐릭터가 계정 목록에 없어요. 대표 캐릭터명을 확인해 주세요.")
    return tuple(sorted(members.values(), key=lambda c: (-(c.level or 0), c.name)))


def parse_profile(data, expected):
    if data is None:
        raise UserError(MISSING)
    char = parse_character(data)
    if (
        char.name.casefold() != expected.name.casefold()
        or char.job != expected.job
        or (char.server and expected.server and char.server != expected.server)
    ):
        raise UserError(
            "목록과 캐릭터 정보가 달라졌어요. /캐릭연동에 대표 캐릭터명을 다시 입력해 주세요."
        )
    raw = numeric(data.get("CombatPower"))
    return Profile(char, int(raw) if raw is not None else None)


class LostArk:
    """목록만 최대 60초 캐시한다. 전투력은 선택할 때마다 프로필을 한 번 요청한다."""

    def __init__(self, key=""):
        self._key = clean_key(key)
        self._session = None
        self._recent = deque()
        self._resume = 0.0
        self._slots = asyncio.Semaphore(5)
        self._clock = time.monotonic
        self._cache = OrderedDict()
        self._locks = [asyncio.Lock() for _ in range(32)]

    @property
    def enabled(self):
        return bool(self._key)

    async def close(self):
        self._cache.clear()
        if self._session is not None:
            await self._session.close()
            self._session = None

    def expire(self):
        now = self._clock()
        for name, (until, _) in list(self._cache.items()):
            if now >= until:
                del self._cache[name]

    def forget(self, name):
        self._cache.pop(name.casefold(), None)

    def _budget(self):
        now = self._clock()
        while self._recent and now - self._recent[0] >= 60:
            self._recent.popleft()
        if len(self._recent) >= 95:
            self._resume = max(self._resume, self._recent[0] + 60)
        if now < self._resume:
            wait = max(1, math.ceil(self._resume - now))
            raise UserError(f"로아 조회 한도에 도달했어요. 약 {wait}초 후 다시 신청해 주세요.")
        self._recent.append(now)

    async def _request(self, path):
        if not self.enabled:
            raise UserError(KEY_HELP)
        async with self._slots:
            self._budget()
            if self._session is None:
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=9, connect=4),
                    cookie_jar=aiohttp.DummyCookieJar(),
                    trust_env=False,
                )
            try:
                async with self._session.get(
                    ORIGIN + path,
                    allow_redirects=False,
                    headers={"Authorization": "bearer " + self._key, "Accept": "application/json"},
                ) as response:
                    status = response.status
                    if status == 429 or response.headers.get("X-RateLimit-Remaining") == "0":
                        reset = response.headers.get("X-RateLimit-Reset", "")
                        wait = int(reset) - time.time() + 1 if re.fullmatch(r"[0-9]{10}", reset) else 60
                        self._resume = max(self._resume, self._clock() + min(61, max(1, wait)))
                    if status == 429:
                        raise UserError("로아 API 조회 한도를 다 썼어요. 1분 뒤 다시 시도해 주세요.")
                    if status in (401, 403):
                        raise UserError(
                            "로아 API 인증에 실패했어요. 운영자가 API 키와 권한을 확인해 주세요."
                        )
                    if status in (204, 400, 404):
                        raise UserError(MISSING)
                    if status != 200:
                        raise UserError(UNAVAILABLE)
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        body.extend(chunk)
                        if len(body) > 2_000_000:
                            raise UserError(INVALID)
                    return json.loads(body, parse_float=Decimal)
            except (aiohttp.ClientError, TimeoutError, OSError):
                raise UserError(UNAVAILABLE) from None
            except (ValueError, RecursionError):
                raise UserError(INVALID) from None

    async def roster(self, name, *, refresh=False):
        name = character_name(name)
        key = name.casefold()
        async with self._locks[hash(key) % len(self._locks)]:
            entry = self._cache.get(key)
            if not refresh and entry and entry[0] > self._clock():
                return entry[1]
            self.forget(name)
            raw = await self._request(f"/characters/{quote(name, safe='')}/siblings")
            rows = parse_roster(raw, name)
            self._cache[key] = (self._clock() + 60, rows)
            while len(self._cache) > 256:
                self._cache.popitem(last=False)
            return rows

    async def profile(self, selected: Character):
        name = character_name(selected.name)
        data = await self._request(f"/armories/characters/{quote(name, safe='')}/profiles")
        return parse_profile(data, selected)
