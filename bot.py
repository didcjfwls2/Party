"""로아 모바출봇 • Discord Gateway로 한 서버에만 명령어를 등록한다."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from datetime import datetime, timedelta

import discord
from discord import app_commands as ac
from discord import ui
from lostark import KEY_HELP, LostArk
from raid import (
    BLUE,
    CAPS,
    DPS,
    JOB_MENUS,
    KST,
    NAMES,
    SUP,
    Raid,
    Store,
    UserError,
    character_name,
    departure_text,
    parse_departure,
)

NO_PINGS = discord.AllowedMentions.none()
# 새 모집 메시지의 고정 문구만 전체 멘션을 허용한다. 카드 편집과 개인 응답은 항상 차단한다.
START_PING = discord.AllowedMentions(everyone=True, roles=False, users=False, replied_user=False)
CONFIRM_SECONDS = 1
BASIC_PERMS = discord.Permissions(
    view_channel=True, send_messages=True, embed_links=True, read_message_history=True
)
CMD = "/모집 총인원:8인 종류:레이드모집 레이드:에기르 하드"


def invite_url(app_id: int, guild_id: int) -> str:
    return (
        discord.utils.oauth_url(
            app_id,
            permissions=BASIC_PERMS,
            guild=discord.Object(id=guild_id),
            scopes=("bot", "applications.commands"),
            disable_guild_select=True,
        )
        + "&integration_type=0"
    )


def safe_text(value: str) -> str:
    # 공대장이 입력한 문자열에서 멘션, 링크, 서식으로 위장한 텍스트를 무력화한다.
    value = value.replace("<", "〈").replace(">", "〉").replace("@", "＠")
    return discord.utils.escape_markdown(value, ignore_links=False)


def role_lines(r: Raid, role: str) -> list[str]:
    """머릿수와 공개 명단만 표시한다. 게임 캐릭터명은 비공개로 유지한다."""
    names = []
    reserved = r.capacity[0 if role == DPS else 1] - r.free(role) - r.joined(role) - r.public_count(role)
    if reserved:
        names.append(f"기존 인원 {reserved}명")
    for uid, chosen in r.members.items():
        if chosen != role:
            continue
        display = safe_text(r.nicknames[uid]) if uid in r.nicknames else f"<@{uid}>"
        job = safe_text(r.jobs.get(uid, "직업 미선택"))
        value = r.powers.get(uid)
        power = str(value) if value is not None else ("확인 불가" if uid in r.characters else "미조회")
        names.append(f"{display} / {job} / 전투력 {power}")
    if r.public_count(role):
        names.append(f"👥 공팟 {NAMES[role]} {r.public_count(role)}명")
    return names


def make_card(r: Raid) -> ui.Container:
    """폰트 배율은 디스코드에 맡기고, 카드 안에서 H1·H2·본문을 구분한다."""
    if r.closed:
        title = "🔒 모집 종료"
        call = "공대장이 모집을 종료했어요."
    elif not r.left:
        title = "✅ 모집 완료"
        call = "레이드 모집이 완료됐어요." if r.start_at else "정원이 찼어요. 출발 준비해 주세요!"
    else:
        title = "📅 레이드 모집" if r.start_at else ("🔥 막차 한 자리" if r.left == 1 else "⚡ 모바출")
        count = {1: "한 분만 더", 2: "두 분만 더", 3: "세 분만 더"}.get(r.left, f"{r.left}명 더")
        call = f"{count} 오시면 " + ("정원이 차요!" if r.start_at else "바로 출발해요!")

    # 각 제목은 새 줄 맨 앞에서 시작해야 Discord가 헤더로 렌더링한다.
    heading = [f"# {title} ┃ {safe_text(r.name)}"]
    if r.start_at:
        heading.append(f"## 🕒 {departure_text(r.start_at)} 출발")
        detail = f"한국 시간  ·  <t:{r.start_at}:R>"
        if not r.closed:
            detail += "  ·  5분 전 신청자 멘션"
        heading.append(detail)
    card = ui.Container(ui.TextDisplay("\n".join(heading)), accent_color=r.color)
    summary = []
    labels = ((DPS, "⚔️ 딜러"), (SUP, "💚 서폿"))
    if r.left and not r.closed:
        slots = [
            f"{label} {r.free(role)}명" if r.free(role) else f"{label} 마감" for role, label in labels
        ]
        summary.append("### " + "　┃　".join(slots))
    summary.append(call)
    summary.append(f"**공격대 인원  {r.filled}/{r.size}명**　·　**공대장** <@{r.host}>")
    if r.voice:
        summary.append(f"**음성 채널**  <#{r.voice}>")
    if r.note:
        summary.append(f"**모집 조건**  {safe_text(r.note)}")
    card.add_item(ui.TextDisplay("\n".join(summary)))
    card.add_item(ui.Separator())
    for (role, label), cap in zip(labels, r.capacity):
        roster = role_lines(r, role)
        content = "\n".join(roster) if roster else "신청 대기 중"
        card.add_item(ui.TextDisplay(f"### {label}  {cap - r.free(role)}/{cap}\n{content}"))

    if r.closed:
        info = "신청 및 취소 잠김"
    elif r.left:
        info = f"**{r.left}자리 모집 중**  ·  신청 버튼으로 참여하세요"
    else:
        info = "취소 시 빈자리 자동 모집"
    if r.original:
        info += f"  ·  기존 {r.original}명 포함"
    if r.characters:
        info += "\n신청 시점 전투력  ·  LOST ARK Open API"
    card.add_item(ui.Separator())
    card.add_item(ui.TextDisplay(info))
    return card


async def tell(
    i: discord.Interaction,
    text: str,
    *,
    completed: bool = False,
    public_id: int | None = None,
    from_picker: bool = False,
) -> None:
    """완료 응답만 1초 뒤 닫고, 선택창·조회 결과·오류는 읽을 수 있게 남긴다."""
    if not i.response.is_done():
        await i.response.send_message(
            text,
            ephemeral=True,
            allowed_mentions=NO_PINGS,
            delete_after=CONFIRM_SECONDS if completed else None,
        )
        return

    # 명령어와 관리 버튼은 별도의 비공개 응답, 선택 메뉴는 기존 비공개 메시지를 갱신한다.
    reply = await i.edit_original_response(content=text, view=None, allowed_mentions=NO_PINGS)
    if not completed or not reply.flags.ephemeral or reply.id == public_id:
        return
    if from_picker and (i.message is None or reply.id != i.message.id):
        return
    # discord.py가 백그라운드에서 지연 삭제하므로 모집 처리나 다른 신청을 막지 않는다.
    await reply.delete(delay=CONFIRM_SECONDS)


async def failure(i, exc):
    exc = getattr(exc, "original", exc)
    if isinstance(exc, UserError):
        msg = str(exc)
    elif isinstance(exc, discord.Forbidden):
        msg = "봇의 채널 보기, 메시지 보내기, 링크 첨부, 메시지 기록 보기 권한을 확인해 주세요."
    elif isinstance(exc, (discord.HTTPException, OSError, asyncio.TimeoutError)):
        msg = "디스코드와 통신하지 못했어요. 현재 모집글을 확인하고 다시 시도해 주세요."
    elif isinstance(exc, sqlite3.Error):
        msg = "모집 기록을 열지 못했어요. 관리자에게 서버 저장 공간을 확인해 달라고 해 주세요."
    else:
        msg = "처리 중 오류가 생겼어요. 관리자에게 서버 연결 상태를 확인해 달라고 해 주세요."
    with contextlib.suppress(discord.HTTPException, OSError):
        await tell(i, msg)


class RaidButton(ui.Button):
    def __init__(self, app, action, label, style, *, disabled=False, emoji=None):
        self.app = app
        self.action = action
        super().__init__(
            style=style, label=label, emoji=emoji, custom_id="loa:v1:" + action, disabled=disabled
        )

    async def callback(self, i: discord.Interaction):
        await self.app.handle_button(i, self.action)


class RaidView(ui.LayoutView):
    """색상 테두리를 유지하는 텍스트 카드와 기존 ID의 버튼 두 줄."""

    def __init__(self, app, raid=None):
        super().__init__(timeout=None if raid is None else 120)
        if raid is not None:
            if raid.start_tag:
                kind = "📅 레이드" if raid.start_at else "⚡ 모바출"
                self.add_item(ui.TextDisplay(f"@everyone  {kind} **{raid.size}인 모집 시작**"))
            self.add_item(make_card(raid))

        S = discord.ButtonStyle
        if raid is None or not raid.closed:
            members = ui.ActionRow()
            for role, label, emoji, style in (
                (DPS, "딜러", "⚔️", S.primary),
                (SUP, "서폿", "💚", S.success),
            ):
                full = raid is not None and raid.free(role) == 0
                members.add_item(
                    RaidButton(
                        app,
                        role,
                        label + (" 마감" if full else " 신청"),
                        style,
                        disabled=full,
                        emoji=emoji,
                    )
                )
            empty = raid is not None and not raid.members
            members.add_item(RaidButton(app, "cancel", "신청 취소", S.secondary, disabled=empty))
            members.add_item(RaidButton(app, "job", "캐릭터 변경", S.secondary, disabled=empty))
            self.add_item(members)

        controls = ui.ActionRow()
        if raid and raid.voice:
            controls.add_item(
                ui.Button(
                    label="음성 채널 열기",
                    emoji="🔊",
                    url=f"https://discord.com/channels/{raid.guild}/{raid.voice}",
                )
            )
        if raid is None or not raid.closed:
            filled = raid is not None and not raid.left
            has_guests = raid is not None and raid.pug_d + raid.pug_s > 0
            controls.add_item(
                RaidButton(
                    app,
                    "pug",
                    "공팟 인원 수정" if filled and has_guests else "공팟인원추가",
                    S.primary,
                    emoji="👥",
                    disabled=filled and not has_guests,
                )
            )
            controls.add_item(RaidButton(app, "edit", "모집 수정", S.secondary))
            controls.add_item(RaidButton(app, "close", "모집 종료", S.secondary))
        if raid is None or raid.closed:
            controls.add_item(RaidButton(app, "open", "모집 재개", S.primary))
        self.add_item(controls)

    async def on_error(self, i, error, item):
        await failure(i, error)


class JobSelect(ui.Select):
    def __init__(self, label, jobs, row):
        super().__init__(
            placeholder=label,
            min_values=1,
            max_values=1,
            row=row,
            options=[discord.SelectOption(label=job, value=job) for job in jobs],
        )

    async def callback(self, i: discord.Interaction):
        await self.view.choose(i, self.values[0])


class JobPicker(ui.View):
    """신청자 본인의 임시 선택창. 실제 좌석은 직업을 선택할 때만 배정한다."""

    def __init__(self, app, mid, user_id, channel_id, role, expected):
        super().__init__(timeout=180)
        self.app, self.mid, self.owner = app, mid, user_id
        self.channel_id, self.role, self.expected = channel_id, role, expected
        self.used = False
        for row, (label, jobs) in enumerate(JOB_MENUS[role]):
            self.add_item(JobSelect(label, jobs, row))

    async def choose(self, i, job):
        self.app.require_server(i)
        if i.user.id != self.owner or i.channel_id != self.channel_id:
            raise UserError("신청한 본인만 선택할 수 있어요.")
        if self.used:
            raise UserError("이미 처리한 선택이에요. 모집 카드에서 다시 눌러 주세요.")
        self.used = True
        try:
            await self.app.modify(i, self.mid, self.role, job=job, expected=self.expected)
        finally:
            self.stop()

    async def on_error(self, i, error, item):
        await failure(i, error)


class LinkModal(ui.Modal):
    """처음 신청하는 사람은 별도 명령 없이 캐릭터 하나만 입력하면 된다."""

    def __init__(self, app, i, mid, role, expected):
        super().__init__(title="내 로스트아크 캐릭터 연동", timeout=180)
        self.app, self.owner, self.channel_id = app, i.user.id, i.channel_id
        self.mid, self.role, self.expected = mid, role, expected
        self.name = ui.TextInput(placeholder="예) 포강이는외로워", min_length=1, max_length=24)
        self.add_item(
            ui.Label(
                text="내 게임 캐릭터명 한 개",
                description="디코 ID와 대표명을 저장해요. 본인 캐릭터만 입력하세요. 비밀번호와 API 키는 입력하지 마세요.",
                component=self.name,
            )
        )

    async def on_submit(self, i):
        self.app.require_server(i)
        if i.user.id != self.owner or i.channel_id != self.channel_id:
            raise UserError("본인이 열었던 신청창만 사용할 수 있어요.")
        await i.response.defer(ephemeral=True, thinking=True)
        link, roster = await self.app.register(i, self.name.value, None)
        await self.app.present(i, self.mid, self.role, self.expected, link, roster)

    async def on_error(self, i, error):
        await failure(i, error)


class PickCharacter(ui.Select):
    def __init__(self, options, start, role):
        choices = []
        for index, char in enumerate(options, start):
            info = [char.job, char.server]
            if char.level is not None:
                info.append(f"아이템 레벨 {char.level:f}")
            choices.append(
                discord.SelectOption(
                    label=char.name, description=" · ".join(filter(None, info)), value=str(index)
                )
            )
        super().__init__(
            placeholder=NAMES[role] + " 캐릭터를 골라 주세요",
            options=choices,
            row=0,
            min_values=1,
            max_values=1,
        )

    async def callback(self, i):
        await self.view.choose(i, self.values[0])


class PageButton(ui.Button):
    def __init__(self, label, number, disabled):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, row=1, disabled=disabled)
        self.number = number

    async def callback(self, i):
        await self.view.switch(i, self.number)


class CharacterPicker(ui.View):
    """클라이언트가 보낸 직업, 전투력, 이름은 사용하지 않는다."""

    def __init__(self, app, mid, uid, channel, role, expected, link, choices, page=0):
        super().__init__(timeout=180)
        self.app, self.mid, self.owner, self.channel_id = app, mid, uid, channel
        self.role, self.expected, self.link, self.choices = role, expected, link, tuple(choices)
        self.page, self.pages, self.used = page, (len(choices) + 24) // 25, False
        self.first = page * 25
        self.add_item(PickCharacter(choices[self.first : self.first + 25], self.first, role))
        if self.pages > 1:
            self.add_item(PageButton("이전", page - 1, page == 0))
            self.add_item(PageButton("다음", page + 1, page + 1 == self.pages))

    def guard(self, i):
        self.app.require_server(i)
        if (i.user.id, i.channel_id) != (self.owner, self.channel_id):
            raise UserError("이 캐릭터 목록은 신청자 본인만 사용할 수 있어요.")
        if self.used or self.is_finished():
            raise UserError("지난 선택창이에요. 모집 카드에서 다시 눌러 주세요.")
        self.app.check_link(i, self.link)

    def message(self):
        suffix = f"　{self.page + 1}/{self.pages}쪽" if self.pages > 1 else ""
        return (
            f"**{NAMES[self.role]} 캐릭터 선택**　{len(self.choices)}개{suffix}\n"
            "3분 안에 선택하세요. 모집 명단에는 디코 이름, 직업, 전투력만 보여요. "
            "선택을 마칠 때까지 기존 자리는 그대로예요."
        )

    async def switch(self, i, page):
        self.guard(i)
        if not 0 <= page < self.pages:
            raise UserError("잘못된 페이지예요.")
        self.used = True
        new = CharacterPicker(
            self.app,
            self.mid,
            self.owner,
            self.channel_id,
            self.role,
            self.expected,
            self.link,
            self.choices,
            page,
        )
        self.stop()
        await i.response.edit_message(content=new.message(), view=new, allowed_mentions=NO_PINGS)

    async def choose(self, i, selected):
        self.guard(i)
        if selected not in {str(n) for n in range(self.first, min(len(self.choices), self.first + 25))}:
            raise UserError("현재 목록에서 캐릭터를 선택해 주세요.")
        self.used = True
        self.stop()
        await i.response.defer(thinking=False)
        character = self.choices[int(selected)]
        # 오래 열어 둔 메뉴는 현재 목록과 다시 대조한다. 프로필 요청 중 좌석을 잠그지 않는다.
        roster = await self.app.loa.roster(self.link[0])
        if not any(
            (c.name, c.job, c.role) == (character.name, character.job, self.role) for c in roster
        ):
            raise UserError("원정대 목록이 바뀌었어요. 모집글에서 다시 신청해 주세요.")
        profile = await self.app.loa.profile(character)
        await self.app.modify(
            i,
            self.mid,
            self.role,
            job=profile.character.job,
            expected=self.expected,
            profile=profile,
            link=self.link,
        )

    async def on_error(self, i, error, item):
        await failure(i, error)


class FormSelect(ui.Select):
    def to_component_dict(self):
        # Discord의 모달 선택 목록에는 메시지용 disabled 필드를 보내지 않는다.
        data = super().to_component_dict()
        data.pop("disabled", None)
        return data


def select_field(modal, title, choices, default, description=None):
    options = [
        discord.SelectOption(label=label, value=str(value), default=str(value) == str(default))
        for label, value in choices
    ]
    select = FormSelect(options=options)
    modal.add_item(ui.Label(text=title, description=description, component=select))
    return select


def chosen(select):
    values = select.values
    if not values:
        values = [option.value for option in select.options if option.default]
    if len(values) != 1 or values[0] not in {option.value for option in select.options}:
        raise UserError("목록에서 한 항목을 선택해 주세요.")
    return values[0]


class PrivateForm(ui.Modal):
    def __init__(self, app, i, title):
        super().__init__(title=title, timeout=300)
        self.app, self.owner, self.channel_id = app, i.user.id, i.channel_id
        self.used = False

    def claim(self, i):
        self.app.require_server(i)
        if (i.user.id, i.channel_id) != (self.owner, self.channel_id) or self.used:
            raise UserError("본인이 방금 연 창에서만 제출할 수 있어요.")
        self.used = True

    async def on_error(self, i, error):
        await failure(i, error)


class DepartureForm(PrivateForm):
    def __init__(self, app, i, size, name, note, voice, notify):
        super().__init__(app, i, "레이드 출발 일시 · 한국 시간")
        self.details = size, name, note, voice, notify
        now = datetime.now(KST)
        default = (now + timedelta(hours=1, minutes=5)).replace(minute=0)
        days = []
        for n in range(25):
            dt = now + timedelta(days=n)
            tag = ("오늘 · ", "내일 · ")[n] if n < 2 else ""
            days.append(
                (f"{tag}{dt:%Y-%m-%d} ({'월화수목금토일'[dt.weekday()]})", dt.date().isoformat())
            )
        self.day = select_field(self, "출발 날짜", days, default.date().isoformat())
        self.hour = select_field(
            self, "시 · 24시간제", [(f"{n:02}시", n) for n in range(24)], default.hour
        )
        self.minute = select_field(self, "분", [(f"{n:02}분", n) for n in range(0, 60, 5)], 0)
        self.exact = ui.TextInput(required=False, max_length=16, placeholder="예) 2027-01-16 21:03")
        self.add_item(
            ui.Label(
                text="다른 날짜나 시각 직접 입력",
                component=self.exact,
                description="목록에 없을 때만 입력하세요. 적으면 위 선택 대신 이 일시가 적용돼요.",
            )
        )

    async def on_submit(self, i):
        self.claim(i)
        value = (
            self.exact.value.strip()
            or f"{chosen(self.day)} {int(chosen(self.hour)):02}:{int(chosen(self.minute)):02}"
        )
        await self.app.post_raid(i, *self.details, start_at=parse_departure(value))


class PublicPartyForm(PrivateForm):
    def __init__(self, app, i, mid, raid):
        super().__init__(app, i, "공팟 인원 추가 · 수정")
        self.mid, self.rev = mid, raid.revision
        self.counts = []
        for role in (DPS, SUP):
            current, free = raid.public_count(role), raid.free(role)
            maximum = current + free
            choices = [
                (f"{n}명" + (" · 모두 채우기" if n == maximum and n else ""), n)
                for n in range(maximum + 1)
            ]
            self.counts.append(
                select_field(
                    self,
                    f"공팟 {NAMES[role]} 최종 인원",
                    choices,
                    maximum,
                    f"현재 공팟 {current}명 · 빈자리 {free}개. 기존 공팟 인원을 포함한 합계예요.",
                )
            )

    async def on_submit(self, i):
        self.claim(i)
        d, s = (int(chosen(c)) for c in self.counts)
        await self.app.modify(i, self.mid, "pug", (self.rev, d, s))


class EditRaid(ui.Modal):
    def __init__(self, app, mid, raid):
        super().__init__(title="모집 수정", timeout=300)
        self.app, self.mid, self.rev = app, mid, raid.revision

        def box(label, value, limit, required=True):
            inp = ui.TextInput(default=str(value), required=required, max_length=limit)
            self.add_item(ui.Label(text=label, component=inp))
            return inp

        self.raid_name = box("레이드 / 난이도", raid.name, 60)
        self.dps = box("지금 더 필요한 딜러 수", raid.free(DPS), 2)
        self.sup = box("지금 더 필요한 서폿 수", raid.free(SUP), 2)
        self.note = box("모집 조건", raid.note, 120, False)
        self.departure = (
            box("한국 시간 · YYYY-MM-DD HH:MM", departure_text(raid.start_at), 16)
            if raid.start_at
            else None
        )

    async def on_submit(self, i: discord.Interaction):
        if not (self.dps.value.strip().isdecimal() and self.sup.value.strip().isdecimal()):
            raise UserError("딜러와 서폿 자리에 0 이상의 정수를 입력해 주세요.")
        await self.app.modify(
            i,
            self.mid,
            "edit",
            (self.rev, self.raid_name.value, self.note.value, int(self.dps.value), int(self.sup.value))
            + ((self.departure.value,) if self.departure else ()),
        )

    async def on_error(self, i, error):
        await failure(i, error)


def moderator(i):
    return bool(i.permissions.manage_messages or i.permissions.manage_guild)


def can_post(channel, person):
    p = channel.permissions_for(person)
    return p.view_channel and p.send_messages


class MobaClient(discord.Client):
    def __init__(self, guild_id: int, store: Store, status, loa_key=""):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True  # 삭제 이벤트용. 메시지 내용, 멤버 목록, 접속 상태 권한 불필요
        super().__init__(intents=intents, allowed_mentions=NO_PINGS, max_messages=None)
        self.target = guild_id
        self.scope = discord.Object(id=guild_id)
        self.store = store
        self.report = status
        self.loa = LostArk(loa_key)
        self._locks = [asyncio.Lock() for _ in range(64)]
        self.sync_lock = asyncio.Lock()
        self.synced = False
        self.retry_task = None
        self.reminder_task = None
        self.tree = ac.CommandTree(self)
        self.tree.on_error = failure
        for name, desc, callback in (
            (
                "모집",
                "모바출 또는 레이드 모집을 시작해요. 기본으로 모집 채널 전체에 알립니다.",
                self.choose_type,
            ),
            (
                "모바출",
                "모이면 바로 출발할 4인 또는 8인 공대를 모집해요. 기본으로 모집 채널 전체에 알립니다.",
                self.recruit,
            ),
            (
                "로아연동",
                "내 로스트아크 캐릭터명 하나를 등록하거나 변경해요. 소유 인증은 하지 않아요.",
                self.register_command,
            ),
            ("내캐릭터", "내 캐릭터 목록을 새로 불러와 나에게만 보여 줘요.", self.roster_command),
            (
                "연동해제",
                "이 서버의 대표 캐릭터 등록을 지워요. 기존 신청은 유지돼요.",
                self.unlink_command,
            ),
            ("모집설정", "기본 모집 채널과 음성 채널 설정을 확인하거나 변경합니다.", self.configure),
            (
                "모집도움말",
                "모집, 신청, 수정, 출발 방법을 나만 볼 수 있게 표시합니다.",
                self.help_command,
            ),
        ):
            self.tree.add_command(
                ac.Command(name=name, description=desc, callback=callback), guild=self.scope
            )

    @property
    def appid(self):
        return self.user.id

    def lock(self, mid):
        return self._locks[(mid >> 22) % len(self._locks)]

    async def setup_hook(self):
        if self.application and self.application.interactions_endpoint_url:
            raise UserError("개발자 포털에서 Interactions Endpoint URL을 비운 새 전용 앱을 사용하세요.")
        self.add_view(RaidView(self))
        self.report("invite", invite_url(self.appid, self.target))
        self.retry_task = asyncio.create_task(self.retry())
        self.reminder_task = asyncio.create_task(self.reminders())

    async def close(self):
        for task in (self.reminder_task, self.retry_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self.loa.close()
        await super().close()

    async def on_ready(self):
        await self.sync_commands()

    async def on_guild_join(self, guild):
        if guild.id == self.target:
            await self.sync_commands()

    async def on_guild_available(self, guild):
        if guild.id == self.target and self.is_ready():
            await self.sync_commands()

    async def on_guild_remove(self, guild):
        if guild.id == self.target:
            self.synced = False
            self.report("wait", "서버에 봇을 초대해 주세요.")

    async def on_disconnect(self):
        if not self.is_closed():
            self.report("busy", "연결 복구 중… 인터넷 연결을 확인해 주세요.")

    async def on_resumed(self):
        await self.sync_commands()

    async def on_error(self, event, *args, **kwargs):
        self.report("warning", "일부 이벤트를 처리하지 못했어요. 연결과 채널 권한을 확인해 주세요.")

    async def sync_commands(self):
        async with self.sync_lock:
            guild = self.get_guild(self.target)
            if guild is None:
                self.report("wait", "아래 초대 주소를 열어 디스코드 서버에 봇을 추가해 주세요.")
                return
            if not self.synced:
                self.report("busy", "명령어를 등록하고 있어요…")
                try:
                    await self.tree.sync(guild=self.scope)
                except (TimeoutError, discord.HTTPException, OSError):
                    self.report(
                        "warning",
                        "명령어 등록 대기 중입니다. 초대 권한을 확인해 주세요. 자동 재시도합니다.",
                    )
                    return
                self.synced = True
            self.report("online", f"{guild.name[:25]}  ·  /모집 명령어를 사용할 수 있어요.")

    def require_server(self, i):
        if i.guild_id != self.target or i.guild is None:
            raise UserError("이 봇에 연결한 서버에서만 사용할 수 있어요.")

    @ac.rename(size="총인원", mode="종류", name="레이드", note="조건", voice="음성", notify="알림")
    @ac.choices(
        size=[ac.Choice(name=f"{n}인", value=n) for n in CAPS],
        mode=[
            ac.Choice(name="모바출모집", value="now"),
            ac.Choice(name="레이드모집", value="scheduled"),
        ],
    )
    @ac.describe(
        size="4인 (딜러 3 · 서폿 1) 또는 8인 (딜러 6 · 서폿 2)",
        mode="모바출모집은 즉시 출발, 레이드모집은 다음 창에서 날짜와 시간을 선택해요.",
        name="레이드와 난이도",
        note="숙련도, 관문, 참여 조건 등 (선택)",
        voice="버튼으로 열 기존 음성 채널 (선택)",
        notify="시작 시 전체 멘션, 만석 시 공대장과 신청자 멘션 (기본 켜짐). 레이드 5분 전 알림은 별도예요.",
    )
    async def choose_type(
        self,
        i: discord.Interaction,
        size: int,
        mode: str,
        name: ac.Range[str, 1, 60],
        note: ac.Range[str, 1, 120] = "",
        voice: discord.VoiceChannel | None = None,
        notify: bool = True,
    ):
        self.require_server(i)
        if size not in CAPS or mode not in ("now", "scheduled"):
            raise UserError("총인원과 모집 종류를 목록에서 선택해 주세요.")
        if mode == "scheduled":
            await i.response.send_modal(DepartureForm(self, i, size, name, note, voice, notify))
            return
        await self.post_raid(i, size, name, note, voice, notify)

    @ac.rename(size="총인원", name="레이드", note="조건", voice="음성", notify="알림")
    @ac.choices(size=[ac.Choice(name=f"{n}인", value=n) for n in CAPS])
    @ac.describe(
        size="4인 (딜러 3 · 서폿 1) 또는 8인 (딜러 6 · 서폿 2)",
        name="레이드와 난이도 (예: 에기르 하드)",
        note="숙련도, 관문, 참여 조건 등 (선택)",
        voice="버튼으로 열 기존 음성 채널 (선택)",
        notify="시작 시 전체 멘션, 만석 시 공대장과 신청자 멘션 (기본 켜짐)",
    )
    async def recruit(
        self,
        i: discord.Interaction,
        size: int,
        name: ac.Range[str, 1, 60],
        note: ac.Range[str, 1, 120] = "",
        voice: discord.VoiceChannel | None = None,
        notify: bool = True,
    ):
        await self.post_raid(i, size, name, note, voice, notify)

    async def post_raid(self, i, size, name, note, voice, notify, start_at=None):
        self.require_server(i)
        if size not in CAPS:
            raise UserError("총인원은 4인 또는 8인으로 선택해 주세요.")
        dps, support = CAPS[size]
        await i.response.defer(ephemeral=True, thinking=True)
        dest, default_voice = self.store.settings(self.appid, self.target)
        channel = i.guild.get_channel(dest) if dest else i.channel
        if not isinstance(channel, discord.TextChannel):
            raise UserError(
                "일반 텍스트 채널에서 실행하거나 /모집설정에서 모집 채널을 다시 지정해 주세요."
            )
        if not can_post(channel, i.user):
            raise UserError("모집글이 올라갈 채널에서 채널 보기와 메시지 보내기 권한이 필요해요.")
        permissions = channel.permissions_for(i.guild.me)
        if not permissions.is_superset(BASIC_PERMS):
            raise UserError(
                "봇에 채널 보기, 메시지 보내기, 링크 첨부, 메시지 기록 보기 권한을 허용해 주세요."
            )
        if voice is None and default_voice:
            voice = i.guild.get_channel(default_voice)
            if not isinstance(voice, discord.VoiceChannel):
                raise UserError("기본 음성 채널을 찾을 수 없어요. /모집설정에서 변경해 주세요.")
        if voice and (voice.guild.id != self.target or not voice.permissions_for(i.user).view_channel):
            raise UserError("이 서버에서 볼 수 있는 음성 채널을 선택해 주세요.")
        r = Raid(
            self.target,
            channel.id,
            i.user.id,
            name,
            size,
            dps,
            support,
            note,
            voice.id if voice else None,
            notify,
            start_at=start_at,
        )
        # 실제 게시 채널에서 봇이 가진 권한만 확인한다. 별도 메시지를 만들지 않는다.
        ping = notify and permissions.mention_everyone
        r.start_tag = ping
        msg = await channel.send(
            view=RaidView(self, r),
            allowed_mentions=START_PING if ping else NO_PINGS,
        )
        r.start_tag = ping and msg.mention_everyone
        try:
            self.store.add(self.appid, msg.id, r)
        except sqlite3.Error:
            with contextlib.suppress(discord.HTTPException, OSError):
                await msg.delete()
            raise
        notice = (
            f"[{size}인 모집글 열기]({msg.jump_url}) · 딜러 {dps}명, 서폿 {support}명 모집 중"
            "\n공대장도 참가한다면 신청 버튼을 눌러 주세요."
        )
        missed = notify and (not ping or not msg.mention_everyone)
        if missed:
            notice += (
                f"\n⚠️ 모집글은 올렸지만 전체 멘션이 적용되지 않았어요. <#{channel.id}> 채널의 "
                "**채널 편집 → 권한**에서 봇에 **@everyone, @here 및 모든 역할 멘션**을 허용해 주세요. "
                "다음 새 모집부터 적용돼요."
            )
        await tell(i, notice, completed=not missed, public_id=msg.id)

    @ac.default_permissions(manage_guild=True)
    @ac.rename(destination="모집채널", voice="기본음성", reset="초기화")
    @ac.describe(
        destination="모집글을 항상 게시할 텍스트 채널",
        voice="별도로 지정하지 않을 때 표시할 음성 채널",
        reset="기존 설정을 비운 뒤 선택한 값을 적용합니다",
    )
    async def configure(
        self,
        i: discord.Interaction,
        destination: discord.TextChannel | None = None,
        voice: discord.VoiceChannel | None = None,
        reset: bool = False,
    ):
        self.require_server(i)
        if not i.permissions.manage_guild:
            raise UserError("서버 관리 권한이 필요해요.")
        dest, vc = (None, None) if reset else self.store.settings(self.appid, self.target)
        if destination:
            if not destination.permissions_for(i.guild.me).is_superset(BASIC_PERMS):
                raise UserError(
                    "봇에 채널 보기, 메시지 보내기, 링크 첨부, 메시지 기록 보기 권한을 먼저 허용해 주세요."
                )
            dest = destination.id
        if voice:
            vc = voice.id
        changed = reset or destination is not None or voice is not None
        if changed:
            self.store.configure(self.appid, self.target, dest, vc)
        where = f"<#{dest}>" if dest else "명령어를 사용한 텍스트 채널"
        audio = f"<#{vc}>" if vc else "모집할 때 직접 선택"
        await tell(
            i,
            f"**모집 채널**　{where}\n**기본 음성**　{audio}\n새로 만드는 모집글부터 적용돼요.",
            completed=changed,
        )

    async def help_command(self, i: discord.Interaction):
        self.require_server(i)
        e = discord.Embed(
            title="⚡ 모바출봇 사용법",
            color=BLUE,
            description=f"`{CMD}`\n**총인원 → 종류 → 레이드** 순서로 입력하세요.",
        )
        e.add_field(
            name="⚡ 모바출모집  /  📅 레이드모집",
            value="**모바출모집**은 모이는 대로 출발해요. 기존 `/모바출`도 쓸 수 있어요.\n"
            "**레이드모집**은 날짜와 시각을 한국 시간으로 선택해요. 출발 5분 전, 현재 신청자만 모집 채널에서 한 번에 멘션해요. 종료된 모집은 알리지 않아요.",
            inline=False,
        )
        e.add_field(
            name="📣 모집 시작 알림",
            value="새 모집글에만 `@everyone`으로 한 번 알려요. 모집 수정·재개·재충원 때는 전체 알림이 없어요. "
            "`알림`을 끄면 시작 및 모집 완료 알림이 꺼지고 레이드 5분 전 신청자 알림은 유지돼요.",
            inline=False,
        )
        e.add_field(
            name="총인원별 자리",
            value="**4인**　딜러 3명 · 서폿 1명\n**8인**　딜러 6명 · 서폿 2명\n"
            "처음에는 빈자리로 시작해요. 공대장도 참가하면 직접 신청해 주세요.",
            inline=False,
        )
        e.add_field(
            name="내 캐릭터로 신청",
            value=(
                "`/로아연동 캐릭터명:포강이는외로워`로 본인 캐릭터 한 개를 등록하세요. 첫 신청 때 바로 등록해도 돼요. "
                "**딜러 신청** 또는 **서폿 신청**을 누르면 내게만 목록이 열려요. 선택하면 디코 이름 기준으로 "
                "`차분 / 블레이드 / 전투력 9295` 형식의 정보가 공개돼요. "
                "**캐릭터 변경**으로 만석에도 교체하거나 같은 캐릭터를 다시 선택해 전투력을 갱신할 수 있어요."
                "\n`/내캐릭터`로 목록 갱신 · `/연동해제`로 연결 삭제. 닉네임 기반 등록이며 소유 인증은 하지 않아요."
                if self.loa.enabled
                else "운영자가 로아 API 키를 설정하기 전에는 **딜러 신청** 또는 **서폿 신청**에서 직업을 직접 선택해요. "
                "전투력은 미조회로 표시돼요. 만석이어도 **캐릭터 변경**으로 직업을 바꿀 수 있어요."
            ),
            inline=False,
        )
        e.add_field(
            name="취소와 마감",
            value="취소하면 해당 역할이 다시 열려요. 알림이 켜져 있으면 다시 찰 때마다 공대장과 현재 신청자에게 모집 완료를 알려요. "
            "공대장과 관리자는 **공팟인원추가**를 눌러 남은 자리를 채우거나 공팟 인원을 줄일 수 있어요. 출발 시각은 **모집 수정**에서 바꾸세요.",
            inline=False,
        )
        e.add_field(
            name="서버 관리",
            value="`/모집설정`으로 모집글 전용 채널과 기본 음성 채널을 지정할 수 있어요.",
            inline=False,
        )
        await i.response.send_message(embed=e, ephemeral=True)

    def my_link(self, i):
        self.require_server(i)
        return self.store.link(self.appid, self.target, i.user.id)

    def check_link(self, i, link):
        if self.my_link(i) != link:
            raise UserError("연동 정보가 바뀌었어요. 모집글에서 다시 신청해 주세요.")

    async def register(self, i, name, previous):
        if not self.loa.enabled:
            raise UserError(KEY_HELP)
        self.check_link(i, previous)
        name = character_name(name)
        roster = await self.loa.roster(name, refresh=True)
        canonical = next(c.name for c in roster if c.name.casefold() == name.casefold())
        link = self.store.relink(self.appid, self.target, i.user.id, canonical, previous)
        if previous and previous[0] != canonical:
            self.loa.forget(previous[0])
        return link, roster

    @ac.rename(name="캐릭터명")
    @ac.describe(name="본인 캐릭터 이름 한 개를 적으세요. 디코 ID와 함께 저장하고 재등록 시 교체합니다.")
    async def register_command(self, i: discord.Interaction, name: ac.Range[str, 1, 24]):
        previous = self.my_link(i)
        await i.response.defer(ephemeral=True, thinking=True)
        link, roster = await self.register(i, name, previous)
        await tell(i, f"✅ {link[0]} 연동 완료 · 캐릭터 {len(roster)}개", completed=True)

    async def roster_command(self, i: discord.Interaction):
        link = self.my_link(i)
        if not link:
            raise UserError("먼저 `/로아연동`으로 본인 캐릭터명 한 개를 등록하세요.")
        await i.response.defer(ephemeral=True, thinking=True)
        roster = await self.loa.roster(link[0], refresh=True)
        self.check_link(i, link)
        lines = [f"**{link[0]}** 기준 · {len(roster)}개 · 나만 보는 목록\n"]
        for role in (DPS, SUP):
            group = [c for c in roster if c.role == role]
            lines.append(f"**{NAMES[role]} {len(group)}개**")
            lines.extend(f"{c.name} / {c.job}" for c in group)
        lines.append("\n모집글에서 신청할 캐릭터를 선택하면 전투력을 조회해요.")
        # 응답 길이 한도를 넘어가는 큰 계정도 뒷부분을 공개 채널에 보내지 않는다.
        text = ""
        chunks = []
        for line in lines:
            if len(text) + len(line) > 1860:
                chunks.append(text)
                text = ""
            text += line + "\n"
        await tell(i, chunks[0] if chunks else text)
        if chunks:
            for part in chunks[1:] + [text]:
                await i.followup.send(part, ephemeral=True, allowed_mentions=NO_PINGS)

    async def unlink_command(self, i: discord.Interaction):
        link = self.my_link(i)
        if not link:
            raise UserError("현재 등록된 캐릭터가 없어요.")
        self.store.relink(self.appid, self.target, i.user.id, None, link)
        self.loa.forget(link[0])
        await tell(i, "연동 해제 완료 · 기존 신청은 유지돼요.", completed=True)

    async def present(self, i, mid, role, expected, link, roster):
        self.check_link(i, link)
        choices = tuple(c for c in roster if c.role == role)
        if not choices:
            raise UserError(
                f"등록은 완료됐어요. 원정대에 {NAMES[role]} 캐릭터가 없어요. "
                "`/내캐릭터`로 확인하거나 `/로아연동`으로 대표 캐릭터를 바꾸세요."
            )
        picker = CharacterPicker(self, mid, i.user.id, i.channel_id, role, expected, link, choices)
        await i.edit_original_response(content=picker.message(), view=picker, allowed_mentions=NO_PINGS)

    async def handle_button(self, i: discord.Interaction, action: str):
        self.require_server(i)
        mid = i.message.id
        if action in (DPS, SUP, "job", "edit", "pug"):
            r = self.store.read(self.appid, self.target, mid, i.channel_id)
            if r.closed:
                raise UserError("공대장이 종료한 모집이에요.")
            if action == "pug":
                r.manager(i.user.id, moderator(i))
                await i.response.send_modal(PublicPartyForm(self, i, mid, r))
                return
            if action == "edit":
                r.manager(i.user.id, moderator(i))
                await i.response.send_modal(EditRaid(self, mid, r))
                return
            current, old_job = r.selection(i.user.id)
            role = current if action == "job" else action
            if role is None:
                raise UserError("신청한 직업이 없어요. 먼저 딜러 또는 서폿 신청을 눌러 주세요.")
            if current != role and r.free(role) <= 0:
                raise UserError(f"{NAMES[role]} 자리가 마감됐어요.")
            expected = r.snapshot(i.user.id)
            if self.loa.enabled:
                link = self.my_link(i)
                if not link:
                    await i.response.send_modal(LinkModal(self, i, mid, role, expected))
                    return
                await i.response.defer(ephemeral=True, thinking=True)
                roster = await self.loa.roster(link[0])
                await self.present(i, mid, role, expected, link, roster)
                return
            picker = JobPicker(self, mid, i.user.id, i.channel_id, role, expected)
            msg = f"**{safe_text(r.name)} · {NAMES[role]}** · API 키 미설정으로 수동 신청\n"
            if current:
                msg += f"기존 신청은 새 직업을 선택할 때까지 유지돼요. 현재 직업은 {old_job or '미선택'}입니다.\n"
            msg += "아래 목록에서 직업 하나를 고르면 명단에 반영돼요. (3분 이내)"
            await i.response.send_message(msg, ephemeral=True, view=picker, allowed_mentions=NO_PINGS)
            return
        await self.modify(i, mid, action)

    async def modify(
        self,
        i: discord.Interaction,
        mid,
        action,
        edit=None,
        *,
        job=None,
        expected=None,
        profile=None,
        link=None,
    ):
        self.require_server(i)
        if job is None:
            await i.response.defer(thinking=True, ephemeral=True)
        elif profile is None:
            # 비공개 직업 메뉴를 완료 메시지로 교체한다. 공개 모집글은 원래 ID로 별도 갱신한다.
            await i.response.defer(thinking=False)
        async with self.lock(mid):
            r, result, alert = self.store.update(
                self.appid,
                self.target,
                mid,
                i.channel_id,
                action,
                i.user.id,
                moderator(i),
                edit,
                job=job,
                nickname=i.user.display_name if job else "",
                character=profile.character.name if profile else None,
                power=profile.power if profile else None,
                link=link,
                expected=expected,
            )
            channel = i.channel
            ok = await self.redraw(channel, mid, r)
            if not ok:
                result += " 화면 갱신이 지연돼요. 채널 권한을 확인해 주세요. 자동 재시도합니다."
            announced = not alert or await self.announce(channel, mid, r)
            if not announced:
                result += " 모집 완료 알림은 보내지 못했어요."
        await tell(
            i,
            result,
            completed=ok and announced,
            public_id=mid,
            from_picker=job is not None,
        )

    async def redraw(self, channel, mid, r):
        try:
            # 4.1 이하의 기존 메시지도 같은 ID로 새 레이아웃으로 바꾼다.
            # 내용과 첨부 항목을 비워야 V2로 전환할 수 있다. 편집 때는 누구도 멘션하지 않는다.
            await channel.get_partial_message(mid).edit(
                content=None,
                embeds=[],
                attachments=[],
                view=RaidView(self, r),
                allowed_mentions=NO_PINGS,
            )
        except discord.NotFound:
            self.store.forget(self.appid, self.target, mid)
            raise UserError("삭제된 모집글이에요. /모집으로 다시 만들어 주세요.") from None
        except (TimeoutError, discord.HTTPException, OSError):
            return False
        self.store.mark_sent(self.appid, self.target, mid, r.revision)
        return True

    @staticmethod
    def recipient_mentions(ids):
        tags = " ".join(f"<@{uid}>" for uid in ids)
        allowed = discord.AllowedMentions(
            everyone=False,
            roles=False,
            replied_user=False,
            users=[discord.Object(id=uid) for uid in ids],
        )
        return tags, allowed

    async def announce(self, channel, mid, r):
        # 공대장이 직접 신청해도 멘션은 한 번만 한다.
        ids = list(dict.fromkeys([r.host, *(int(u) for u in r.members)]))
        mentions, allow = self.recipient_mentions(ids)
        msg = f"✅ [모집 완료](https://discord.com/channels/{r.guild}/{r.channel}/{mid})"
        if r.voice:
            msg += f" · <#{r.voice}>"
        msg += (
            f"  {departure_text(r.start_at)} 출발 (한국 시간)" if r.start_at else "  출발 준비해 주세요!"
        )
        try:
            await channel.send(f"{msg}\n{mentions}", allowed_mentions=allow)
            return True
        except (TimeoutError, discord.HTTPException, OSError):
            return False

    async def send_reminder(self, guild, mid):
        # 신청/취소/수정과 같은 잠금을 잡은 뒤 실제 전송 시점의 신청자와 출발 시각을 다시 읽는다.
        async with self.lock(mid):
            try:
                raid = self.store.read(self.appid, self.target, mid)
            except UserError:
                return
            now = int(time.time())
            if not raid.needs_reminder(now):
                return
            channel = guild.get_channel(raid.channel)
            if not channel:
                raise UserError("레이드 알림을 보낼 모집 채널을 찾지 못했어요.")
            stamp = raid.start_at
            minutes = (stamp - now + 59) // 60
            mentions, allowed = self.recipient_mentions([int(uid) for uid in raid.members])
            link = f"https://discord.com/channels/{raid.guild}/{raid.channel}/{mid}"
            msg = f"⏰ **출발 {minutes}분 전**  ┃  {safe_text(raid.name)}\n"
            msg += f"**{departure_text(stamp)}** (한국 시간)  ·  [모집글 열기]({link})"
            if raid.voice:
                msg += f"  ·  <#{raid.voice}>"
            # 같은 예약 시각에 대한 재요청은 같은 nonce를 쓴다. 원본이 삭제되면 답장도 생성되지 않는다.
            try:
                await channel.send(
                    f"{msg}\n{mentions}",
                    allowed_mentions=allowed,
                    reference=channel.get_partial_message(mid).to_reference(fail_if_not_exists=True),
                    nonce=f"{mid:x}-{stamp // 60:x}",
                )
            except discord.NotFound as exc:
                if exc.code == 10008:
                    self.store.forget(self.appid, self.target, mid)
                    return
                raise
            self.store.mark_reminded(self.appid, self.target, mid, stamp)

    async def reminders(self):
        await self.wait_until_ready()
        retry_after = {}
        while not self.is_closed():
            try:
                guild = self.get_guild(self.target)
                if self.is_ready() and guild:
                    now = int(time.time())
                    retry_after = {mid: end for mid, end in retry_after.items() if end > now}
                    for (mid,) in self.store.due(self.appid, self.target, now):
                        if mid in retry_after:
                            continue
                        try:
                            await self.send_reminder(guild, mid)
                        except (UserError, discord.HTTPException, OSError, sqlite3.Error, TimeoutError):
                            retry_after[mid] = now + 15
                            self.report(
                                "warning",
                                "출발 알림을 보내지 못했어요. 채널 권한을 확인해 주세요. 출발 전까지 재시도합니다.",
                            )
            except sqlite3.Error:
                self.report("warning", "출발 일정을 읽을 수 없어요. 저장소 상태를 확인해 주세요.")
                await asyncio.sleep(5)
            await asyncio.sleep(1)

    async def retry(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                self.loa.expire()
                guild = self.get_guild(self.target)
                if self.is_ready() and guild:
                    if not self.synced:
                        await self.sync_commands()
                    for (mid,) in self.store.pending(self.appid, self.target):
                        async with self.lock(mid):
                            try:
                                r = self.store.read(self.appid, self.target, mid)
                                channel = guild.get_channel(r.channel)
                                if channel:
                                    await self.redraw(channel, mid, r)
                            except UserError:
                                continue
            except (OSError, discord.HTTPException, sqlite3.Error):
                self.report("warning", "모집글을 갱신하지 못했어요. 잠시 후 다시 시도합니다.")
            await asyncio.sleep(45)

    async def on_raw_message_delete(self, payload):
        if payload.guild_id == self.target:
            self.store.forget(self.appid, self.target, payload.message_id)

    async def on_raw_bulk_message_delete(self, payload):
        if payload.guild_id == self.target:
            with self.store.transaction():
                for mid in payload.message_ids:
                    self.store.forget(self.appid, self.target, mid)
