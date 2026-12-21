"""실행, 설정 경로와 Windows 자격 증명 관리자. 토큰은 로그에 남기지 않는다."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sqlite3
import sys
from pathlib import Path

import discord
from bot import MobaClient
from raid import Store, UserError

CREDENTIAL_NAME = "LoaMobaBot/Discord"
LOA_CREDENTIAL = "LoaMobaBot/Lostark"
ROOT = Path(__file__).resolve().parents[1]
PORTAL = "https://discord.com/developers/applications"
# 외부 HTTP 오류의 세부 내용, 인증 헤더, 상호작용 URL은 화면이나 파일에 기록하지 않는다.
logging.getLogger("discord").addHandler(logging.NullHandler())
logging.getLogger("discord").propagate = False


def home():
    override = os.getenv("LOA_DATA_DIR")
    if override:
        path = Path(override).expanduser()
    elif os.name == "nt":
        path = Path(os.getenv("LOCALAPPDATA", Path.home() / "AppData/Local")) / "LoaMobaBot"
    else:
        path = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local/share")) / "LoaMobaBot"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def guild_number(value):
    value = value.strip()
    if not re.fullmatch(r"[0-9]{15,19}", value) or not 0 < int(value) < 2**63:
        raise UserError("서버 아이콘을 우클릭한 뒤 ‘서버 ID 복사’로 가져온 숫자를 넣어 주세요.")
    return int(value)


def token_value(value):
    value = value.strip().removeprefix("Bot ").strip()
    if (
        not value
        or not value.isascii()
        or any(c.isspace() for c in value)
        or value.startswith("eyJ")
        or len(value) < 20
        or len(value) > 512
        or "://" in value
    ):
        raise UserError("개발자 포털의 Bot 탭에서 복사한 봇 토큰을 넣어 주세요.")
    return value


def saved_token(target=CREDENTIAL_NAME):
    if sys.platform != "win32":
        return ""
    import win32cred

    try:
        record = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
    except Exception as exc:
        if getattr(exc, "winerror", None) == 1168:
            return ""
        raise
    value = record["CredentialBlob"]
    if isinstance(value, bytes):
        value = value.decode("utf-16-le")
    return value.rstrip("\0")


def save_token(value, target=CREDENTIAL_NAME):
    if sys.platform != "win32":
        raise OSError("Windows 전용")
    import win32cred

    win32cred.CredWrite(
        {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": target,
            "UserName": "DiscordBot" if target == CREDENTIAL_NAME else "LostarkOpenAPI",
            "CredentialBlob": value.encode("utf-16-le"),
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        },
        0,
    )


def forget_token(target=CREDENTIAL_NAME):
    if sys.platform == "win32":
        import win32cred

        try:
            win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception as exc:
            if getattr(exc, "winerror", None) != 1168:
                raise


@contextlib.contextmanager
def exclusive(folder):
    with (folder / "instance.lock").open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(f.fileno()).st_size == 0:
                    f.write(b"x")
                    f.flush()
                    f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise UserError(
                "같은 저장소를 쓰는 봇이 이미 실행 중이에요. 서비스 복제본은 1개만 사용하세요."
            ) from None
        yield


async def serve(folder, guild, token, report, stop, loa_key=""):
    with exclusive(folder):
        db = Store(folder / "raids.sqlite3")
        try:
            client = MobaClient(guild, db, report, loa_key)
            async with client:
                task = asyncio.create_task(client.start(token, reconnect=True))
                try:
                    while not task.done():
                        if stop.is_set():
                            return
                        await asyncio.wait([task], timeout=0.25)
                    await task
                finally:
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
        finally:
            db.close()


def run_session(folder, guild, token, report, stop, loa_key=""):
    try:
        asyncio.run(serve(folder, guild, token, report, stop, loa_key))
    except UserError as exc:
        report("error", str(exc))
    except discord.LoginFailure:
        report("error", "로그인 실패. Bot → Reset Token에서 발급한 새 토큰을 사용하세요.")
    except discord.PrivilegedIntentsRequired:
        report("error", "게이트웨이 권한을 확인해 주세요. 원본 코드는 특수 권한이 필요 없어요.")
    except (discord.HTTPException, discord.GatewayNotFound, discord.ConnectionClosed):
        report("error", "디스코드 연결 실패. 인터넷과 개발자 포털의 봇 설정을 확인해 주세요.")
    except sqlite3.Error:
        report("error", "모집 기록을 열 수 없어요. 데이터 폴더 및 디스크 여유 공간을 확인해 주세요.")
    except OSError:
        report("error", "서버의 외부 인터넷 연결과 /data 쓰기 권한을 확인해 주세요.")
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001 - 외부 오류 내용은 로그에 노출하지 않는다.
        report("error", f"시작 중 오류가 발생했어요. 오류 종류는 {type(exc).__name__}입니다.")
    finally:
        report("done", "")
