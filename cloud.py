"""로아 모바출봇용 Railway 시작 파일. 토큰은 실행 환경에서만 받는다."""

from __future__ import annotations

import os
import signal
import sys
import threading
from pathlib import Path

from bot import COMMAND_LABELS, MobaClient
from lostark import clean_key
from raid import Store, UserError
from runtime import guild_number, run_session, token_value

DATA = Path("/data")


def data_directory() -> Path:
    # 볼륨이 빠진 배포에서 새 DB가 생성돼 모집 명단이 비어 보이는 문제를 막는다.
    mount = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "")
    if not mount or Path(mount) != DATA or not DATA.is_dir():
        raise UserError("이 봇 서비스에 Volume을 연결하고 Mount Path를 /data 로 설정한 뒤 배포하세요.")
    return DATA


def check() -> int:
    """빌드 때 디스코드 로그인이나 저장소 접근 없이 검사한다."""
    store = Store(":memory:")
    try:
        client = MobaClient(123456789012345678, store, lambda *_: None)
        commands = [c.name for c in client.tree.get_commands(guild=client.scope)]
        if commands != ["모바출", "파티모집", "캐릭연동"] or client.tree.get_commands():
            raise RuntimeError("명령어를 확인하세요.")
        print("명령어 검사 완료  " + "  ".join("/" + c for c in commands))
    finally:
        store.close()
    return 0


def start(stop: threading.Event) -> int:
    raw = os.environ.pop("DISCORD_TOKEN", "")
    if not raw.strip():
        raise UserError("봇 서비스의 Variables에 DISCORD_TOKEN을 추가한 뒤 배포하세요.")
    token = token_value(raw)
    loa_key = clean_key(os.environ.pop("LOSTARK_API_KEY", ""))
    gid = os.getenv("DISCORD_GUILD_ID", "")
    if not gid.strip():
        raise UserError("봇 서비스의 Variables에 DISCORD_GUILD_ID를 추가한 뒤 배포하세요.")
    guild = guild_number(gid)
    folder = data_directory()
    invite = ""
    failed = False

    def report(kind, message):
        nonlocal invite, failed
        if kind == "invite":
            invite = message
            return
        if kind == "error":
            failed = True
        if kind == "online":
            print(f"연결 완료 · {COMMAND_LABELS}", flush=True)
        elif kind == "wait" and invite:
            print("봇 초대와 서버 ID를 확인하세요. 초대 주소", invite, flush=True)
        elif kind != "done" and message:
            print(message, flush=True)

    print("저장소 /data 확인 완료 · 디스코드 연결 중…", flush=True)
    if loa_key:
        print("로아 API 키 설정됨 · 캐릭터 선택 모드", flush=True)
    else:
        print("LOSTARK_API_KEY 미설정 · 직업 수동 선택 모드", flush=True)
    run_session(folder, guild, token, report, stop, loa_key)
    if not stop.is_set() and not failed:
        print("연결이 예기치 않게 끝났어요. 재시작을 요청합니다.", flush=True)
    return 0 if stop.is_set() else 1


def main():
    if sys.argv[1:] == ["--check"]:
        return check()
    if sys.argv[1:]:
        raise UserError("토큰과 서버 ID는 Railway의 Variables에만 입력하세요.")
    os.umask(0o077)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    return start(stop)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except UserError as error:
        print("설정 확인 ·", error, flush=True)
        sys.exit(2)
    except Exception as error:  # noqa: BLE001 - 외부 오류 내용은 로그에 노출하지 않는다.
        print("시작 실패 ·", type(error).__name__, flush=True)
        sys.exit(1)
