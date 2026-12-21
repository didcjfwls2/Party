"""한 공대의 모집 상태와 영구 저장. 외부 서비스 없이 단독으로 테스트 가능."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import InitVar, asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

DPS, SUP = "d", "s"
NAMES = {DPS: "딜러", SUP: "서폿"}
CAPS = {4: (3, 1), 8: (6, 2)}
KST = timezone(timedelta(hours=9), "KST")
REMINDER_SECONDS = 5 * 60

# 각 메뉴를 25개 이하로 유지한다. 표기와 역할 검증은 같은 목록을 공유한다.
JOB_MENUS = {
    DPS: (
        (
            "전사 · 무도가 · 헌터",
            (
                "버서커",
                "디스트로이어",
                "워로드",
                "슬레이어",
                "배틀마스터",
                "인파이터",
                "기공사",
                "창술사",
                "스트라이커",
                "브레이커",
                "데빌헌터",
                "블래스터",
                "호크아이",
                "스카우터",
                "건슬링어",
            ),
        ),
        (
            "마법사 · 암살자 · 스페셜리스트 · 가디언나이트",
            (
                "아르카나",
                "서머너",
                "소서리스",
                "데모닉",
                "블레이드",
                "리퍼",
                "소울이터",
                "기상술사",
                "환수사",
                "차원술사",
                "가디언나이트",
            ),
        ),
    ),
    SUP: (("서폿 직업", ("도화가", "바드", "홀리나이트", "발키리")),),
}
JOBS = {role: frozenset(job for _, jobs in menus for job in jobs) for role, menus in JOB_MENUS.items()}
BLUE, RED, GREEN, GRAY = 0x62B7FF, 0xFF525C, 0x36C887, 0x8D95A8


class UserError(Exception):
    """채팅에 그대로 표시해도 되는 오류."""


def parse_departure(value: str) -> int:
    """Discord와 호스팅 국가에 관계없이 한국 표준시로 입력받아 UTC 초로 저장한다."""
    try:
        dt = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    except ValueError:
        raise UserError("한국 시간으로 날짜와 시각을 확인해 주세요. 예) 2027-01-15 21:30") from None
    stamp = int(dt.timestamp())
    if stamp <= time.time():
        raise UserError(
            "이미 지난 시각이에요. 한국 시간 기준으로 앞으로 출발할 날짜와 시각을 골라 주세요."
        )
    return stamp


def departure_text(stamp: int) -> str:
    return datetime.fromtimestamp(stamp, KST).strftime("%Y-%m-%d %H:%M")


def character_name(value: str) -> str:
    name = unicodedata.normalize("NFC", value.strip()) if isinstance(value, str) else ""
    if not re.fullmatch(r"[가-힣a-zA-Z0-9]{1,24}", name):
        raise UserError("서버명이나 공백 없이 로스트아크 캐릭터명 한 개를 입력해 주세요.")
    return name


def clean(text: str, limit: int, required: bool = False) -> str:
    text = " ".join("".join(c for c in text if unicodedata.category(c) != "Cf").split())
    if required and not text:
        raise UserError("레이드 이름을 입력해 주세요.")
    if len(text) > limit:
        raise UserError(f"입력한 내용을 {limit}자 이내로 줄여 주세요.")
    return text


@dataclass
class Raid:
    guild: int
    channel: int
    host: int
    name: str
    size: int
    d: int  # 기존 인원을 제외한 신청 가능 딜러 총수
    s: int
    note: str = ""
    voice: int | None = None
    notify: bool = True
    members: dict[str, str] = field(default_factory=dict)
    closed: bool = False
    notified: bool = False
    revision: int = 0

    jobs: dict[str, str] = field(default_factory=dict)
    nicknames: dict[str, str] = field(default_factory=dict)
    characters: dict[str, str] = field(default_factory=dict)
    powers: dict[str, int | None] = field(default_factory=dict)
    changes: dict[str, int] = field(default_factory=dict)
    # d, s 정원 안에서 디스코드 계정 없이 확보한 공팟 자리. 기존 인원과는 구분한다.
    pug_d: int = 0
    pug_s: int = 0
    start_at: int | None = None
    reminded_for: int | None = None
    # 4.1 이전 카드의 기본값은 False. 실제 전송한 시작 문구만 편집 후에도 표시한다.
    start_tag: bool = False
    restored: InitVar[bool] = False

    def __post_init__(self, restored):
        # 예전 설치본의 카드만 기존 정원 그대로 읽고, 새 모집은 4/8인만 허용한다.
        if self.size not in CAPS and not (restored and self.size == 16):
            raise UserError("총인원은 4인 또는 8인 중에서 선택해 주세요.")
        self.name = clean(self.name, 60, True)
        self.note = clean(self.note, 120)
        if self.start_at is not None and not restored and self.start_at <= time.time():
            raise UserError("출발 시각은 현재 시각보다 늦어야 해요.")
        self.validate()
        if self.revision == 0 and self.d + self.s == 0:
            raise UserError("처음 모집할 때는 딜러 또는 서폿이 한 자리 이상 필요해요.")

    @property
    def capacity(self):
        if self.size == 16:  # 이전 버전 저장 기록
            return 12, 4
        return CAPS[self.size]

    def selection(self, user_id):
        key = str(user_id)
        return self.members.get(key), self.jobs.get(key)

    def snapshot(self, user_id):
        key = str(user_id)
        return (*self.selection(user_id), self.characters.get(key), self.changes.get(key, 0))

    def validate(self):
        dmax, smax = self.capacity
        if (
            min(self.pug_d, self.pug_s, self.free(DPS), self.free(SUP)) < 0
            or self.d > dmax
            or self.s > smax
        ):
            raise UserError(
                f"{self.size}인 공대는 딜러 {dmax}명, 서폿 {smax}명까지예요. "
                f"버튼으로 신청한 딜러 {self.joined(DPS)}명, 서폿 {self.joined(SUP)}명도 정원에 포함돼요."
            )

    def joined(self, role):
        return list(self.members.values()).count(role)

    def public_count(self, role):
        return self.pug_d if role == DPS else self.pug_s

    def free(self, role):
        return (self.d if role == DPS else self.s) - self.joined(role) - self.public_count(role)

    @property
    def original(self):
        return self.size - self.d - self.s

    @property
    def left(self):
        return self.d + self.s - len(self.members) - self.pug_d - self.pug_s

    def needs_reminder(self, now: int) -> bool:
        return bool(
            self.start_at is not None
            and now < self.start_at <= now + REMINDER_SECONDS
            and self.reminded_for != self.start_at
            and not self.closed
            and self.members
        )

    @property
    def filled(self):
        return self.size - self.left

    @property
    def color(self):
        if self.closed:
            return GRAY
        return GREEN if self.left == 0 else RED if self.left == 1 else BLUE

    def manager(self, user_id, moderator):
        if user_id != self.host and not moderator:
            raise UserError("공대장 또는 이 채널의 메시지 관리 권한이 있는 사람만 변경할 수 있어요.")

    def change(
        self,
        action,
        user_id,
        moderator=False,
        *,
        edit=None,
        job=None,
        nickname="",
        expected=None,
        character=None,
        power=None,
    ):
        user = str(user_id)
        current = self.members.get(user)
        had_vacancy = self.left > 0
        if action in ("close", "open", "edit", "pug"):
            self.manager(user_id, moderator)
        if action == "close":
            if self.closed:
                raise UserError("이미 종료한 모집이에요.")
            self.closed = True
            result = "모집을 종료했어요. 신청과 취소를 잠갔습니다."
        elif action == "open":
            if not self.closed:
                raise UserError("이미 열려 있는 모집이에요.")
            self.closed = False
            result = "모집을 다시 열었어요. 남은 자리가 없으면 인원을 수정해 주세요."
        elif self.closed:
            raise UserError("공대장이 종료한 모집이에요.")
        elif action == "pug":
            rev, d, s = edit
            if rev != self.revision:
                raise UserError("명단이 바뀌었어요. 공팟 버튼을 다시 눌러 남은 자리를 확인해 주세요.")
            if not (0 <= d <= self.d - self.joined(DPS) and 0 <= s <= self.s - self.joined(SUP)):
                raise UserError("공팟 인원이 남은 자리를 초과해요. 역할별 빈자리를 확인해 주세요.")
            self.pug_d, self.pug_s = d, s
            result = f"공팟 반영 완료 · 딜러 {d}명, 서폿 {s}명 · 남은 자리 {self.left}개"
        elif action == "edit":
            rev, name, note, d, s, *time_edit = edit
            if rev != self.revision:
                raise UserError("수정하는 동안 명단이 바뀌었어요. 최신 모집글에서 다시 수정해 주세요.")
            if d < 0 or s < 0:
                raise UserError("남은 자리는 0 이상의 정수로 입력해 주세요.")
            name, note = clean(name, 60, True), clean(note, 120)
            nd, ns = self.joined(DPS) + self.pug_d + d, self.joined(SUP) + self.pug_s + s
            if nd > self.capacity[0] or ns > self.capacity[1]:
                raise UserError(
                    f"신청자와 공팟 인원을 포함하면 정원을 초과해요. 남은 자리는 딜러 "
                    f"{self.capacity[0] - self.joined(DPS) - self.pug_d}명, 서폿 "
                    f"{self.capacity[1] - self.joined(SUP) - self.pug_s}명까지 입력할 수 있어요."
                )
            if (
                time_edit
                and self.start_at is not None
                and time_edit[0].strip() != departure_text(self.start_at)
            ):
                new_time = parse_departure(time_edit[0])
                if new_time != self.start_at:
                    self.start_at = new_time
                    self.reminded_for = None
            self.name, self.note, self.d, self.s = name, note, nd, ns
            result = "신청자 명단을 유지하고 모집글을 수정했어요."
        elif action == "cancel":
            if current is None:
                raise UserError(
                    "이 카드에서 직접 신청한 내역이 없어요. 기존 인원은 공대장이 수정할 수 있어요."
                )
            del self.members[user]
            self.jobs.pop(user, None)
            self.nicknames.pop(user, None)
            self.characters.pop(user, None)
            self.powers.pop(user, None)
            self.changes[user] = self.revision + 1
            result = f"{NAMES[current]} 신청을 취소했어요."
        elif action in NAMES:
            if expected is not None and expected not in (
                self.selection(user_id),
                self.snapshot(user_id),
            ):
                raise UserError("이미 신청 내용이 바뀌었어요. 모집 카드에서 다시 선택해 주세요.")
            if character is not None:
                character = character_name(character)
                if not job or (action == SUP) != (job in JOBS[SUP]):
                    raise UserError("신청한 역할과 캐릭터 직업이 다릅니다.")
                if power is not None and (type(power) is not int or not 0 <= power < 10**12):
                    raise UserError("전투력 데이터를 확인할 수 없어요.")
                if any(
                    k != user and v.casefold() == character.casefold()
                    for k, v in self.characters.items()
                ):
                    raise UserError("이 캐릭터는 이미 이 모집에 신청했어요.")
            elif job not in JOBS[action]:
                raise UserError(f"{NAMES[action]} 목록에서 직업을 선택해 주세요.")
            # 다른 역할이 마감됐다면 기존 자리를 유지한다. 같은 자리의 직업은 만석이어도 변경 가능하다.
            if current != action and self.free(action) <= 0:
                raise UserError(f"{NAMES[action]} 자리가 마감됐어요.")
            nick = clean(nickname[:32], 32) or f"참가자 {user[-4:]}"
            if (
                character is None
                and user not in self.characters
                and current == action
                and self.jobs.get(user) == job
                and self.nicknames.get(user) == nick
            ):
                raise UserError(f"이미 {job} 직업으로 신청했어요.")
            self.members[user] = action
            self.jobs[user] = job
            self.nicknames[user] = nick
            text = "변경" if current else "신청"
            self.changes[user] = self.revision + 1
            if character is not None:
                self.characters[user] = character
                self.powers[user] = power
                strength = str(power) if power is not None else "확인 불가"
                result = f"{NAMES[action]} {text} 완료!  {character} / {job} / 전투력 {strength}"
            else:
                self.characters.pop(user, None)
                self.powers.pop(user, None)
                result = f"{NAMES[action]} · {job} {text} 완료! (수동 신청)"
        else:
            raise UserError("이 버튼은 지원하지 않아요.")
        self.revision += 1
        self.validate()
        # 빈자리 → 만석 전환만 알린다. 구버전 카드에 남은 notified=True도 다음 충원을 막지 않는다.
        alert = had_vacancy and self.left == 0 and self.notify and not self.closed
        self.notified = self.left == 0 and (self.notified or alert)
        return result, alert


class Store:
    """메시지별 단일 트랜잭션으로 재검사하고 수정한다. 토큰은 저장하지 않는다."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, timeout=2.0, isolation_level=None)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS cards (
                mid INTEGER PRIMARY KEY, bot INTEGER NOT NULL,
                guild INTEGER NOT NULL, channel INTEGER NOT NULL,
                payload TEXT NOT NULL, dirty INTEGER NOT NULL DEFAULT 0,
                modified INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS pending ON cards (bot, guild, dirty);
            CREATE INDEX IF NOT EXISTS departure ON cards (bot, guild, json_extract(payload, '$.start_at'));
            CREATE TABLE IF NOT EXISTS loa_links (
                bot INTEGER NOT NULL, guild INTEGER NOT NULL, uid INTEGER NOT NULL,
                anchor TEXT NOT NULL, generation TEXT NOT NULL, PRIMARY KEY (bot,guild,uid)
            );
            CREATE TABLE IF NOT EXISTS destinations (
                bot INTEGER NOT NULL, guild INTEGER NOT NULL,
                channel INTEGER, voice INTEGER, PRIMARY KEY (bot, guild)
            );
        """)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def link(self, bot, guild, user_id):
        return self.db.execute(
            "SELECT anchor,generation FROM loa_links WHERE bot=? AND guild=? AND uid=?",
            (bot, guild, user_id),
        ).fetchone()

    def relink(self, bot, guild, user_id, name, previous):
        with self.transaction():
            if self.link(bot, guild, user_id) != previous:
                raise UserError("연동 정보가 바뀌었어요. 다시 시도해 주세요.")
            key = (bot, guild, user_id)
            if name is None:
                self.db.execute("DELETE FROM loa_links WHERE bot=? AND guild=? AND uid=?", key)
                return None
            # 기존에 열어 둔 선택창은 같은 이름으로 재등록해도 무효화한다.
            value = (name, uuid.uuid4().hex)
            self.db.execute("INSERT OR REPLACE INTO loa_links VALUES(?,?,?,?,?)", key + value)
            return value

    def settings(self, bot, guild):
        return self.db.execute(
            "SELECT channel,voice FROM destinations WHERE bot=? AND guild=?", (bot, guild)
        ).fetchone() or (None, None)

    def configure(self, bot, guild, channel, voice):
        self.db.execute(
            "INSERT OR REPLACE INTO destinations VALUES(?,?,?,?)", (bot, guild, channel, voice)
        )

    def add(self, bot, mid, raid):
        self.db.execute(
            "INSERT INTO cards VALUES(?,?,?,?,?,0,?)",
            (mid, bot, raid.guild, raid.channel, json.dumps(asdict(raid)), int(time.time())),
        )

    def read(self, bot, guild, mid, channel=None):
        row = self.db.execute(
            "SELECT payload FROM cards WHERE bot=? AND guild=? AND mid=?", (bot, guild, mid)
        ).fetchone()
        if row is None:
            raise UserError(
                "저장소에 이 모집 기록이 없어요. PC에서 만든 모집글은 기존 기록을 옮겨야 계속 쓸 수 있어요."
            )
        raid = Raid(**json.loads(row[0]), restored=True)
        if channel is not None and channel != raid.channel:
            raise UserError("원래 모집 채널에서 사용해 주세요.")
        return raid

    def update(
        self,
        bot,
        guild,
        mid,
        channel,
        action,
        user_id,
        moderator=False,
        edit=None,
        *,
        job=None,
        nickname="",
        expected=None,
        character=None,
        power=None,
        link=None,
    ):
        with self.transaction():
            if character is not None and (link is None or self.link(bot, guild, user_id) != link):
                raise UserError("연동 정보가 변경됐어요. 모집 카드에서 다시 신청하세요.")
            raid = self.read(bot, guild, mid, channel)
            result, alert = raid.change(
                action,
                user_id,
                moderator,
                edit=edit,
                job=job,
                nickname=nickname,
                expected=expected,
                character=character,
                power=power,
            )
            self.db.execute(
                "UPDATE cards SET payload=?,dirty=1,modified=? WHERE mid=?",
                (json.dumps(asdict(raid)), int(time.time()), mid),
            )
        return raid, result, alert

    def pending(self, bot, guild):
        return self.db.execute(
            "SELECT mid FROM cards WHERE bot=? AND guild=? AND dirty=1 ORDER BY modified", (bot, guild)
        ).fetchall()

    def due(self, bot, guild, now):
        return self.db.execute(
            """SELECT mid FROM cards WHERE bot=? AND guild=?
               AND json_extract(payload,'$.start_at') > ?
               AND json_extract(payload,'$.start_at') <= ?
               AND json_extract(payload,'$.reminded_for') IS NOT json_extract(payload,'$.start_at')
               AND NOT json_extract(payload,'$.closed')
               AND json_extract(payload,'$.members') != '{}'
               ORDER BY json_extract(payload,'$.start_at')""",
            (bot, guild, now, now + REMINDER_SECONDS),
        ).fetchall()

    def mark_reminded(self, bot, guild, mid, stamp):
        # 명단과 수정 창의 revision은 유지하고 전송이 성공한 출발 시각만 기록한다.
        self.db.execute(
            """UPDATE cards SET payload=json_set(payload,'$.reminded_for',?)
               WHERE bot=? AND guild=? AND mid=? AND json_extract(payload,'$.start_at')=?""",
            (stamp, bot, guild, mid, stamp),
        )

    def mark_sent(self, bot, guild, mid, revision):
        self.db.execute(
            """UPDATE cards SET dirty=0 WHERE bot=? AND guild=? AND mid=?
               AND json_extract(payload,'$.revision')=?""",
            (bot, guild, mid, revision),
        )

    def forget(self, bot, guild, mid):
        self.db.execute("DELETE FROM cards WHERE bot=? AND guild=? AND mid=?", (bot, guild, mid))
