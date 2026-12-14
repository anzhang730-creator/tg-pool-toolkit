from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar
from zipfile import ZIP_DEFLATED, ZipFile

_T = TypeVar("_T")
_METADATA = ".telegram-profile.json"
_RETRIES = 5
_RETRY_INTERVAL = 2.0


def ui_texts(lang: str = "en") -> dict[str, tuple[str, ...]]:
    tables = {
        "en": {
            "phone_login": ("log in by phone number", "login by phone number", "log in using your phone number"),
            "phone_page": ("your phone number", "enter your phone number"),
            "country_code": ("country code", "calling code"),
            "phone": ("phone number", "your phone"),
            "next": ("next", "continue"),
            "code": ("code", "login code", "verification code", "confirmation code"),
            "code_page": ("enter code", "enter the code", "check your telegram messages", "we've sent the code", "verification code"),
            "password": ("password", "your password", "enter your password"),
            "password_page": ("two-step verification", "two-step authentication", "enter your password", "password hint"),
            "submit": ("next", "continue", "submit", "log in", "sign in"),
            "main": ("search", "archived chats", "new message", "saved messages", "all chats"),
        },
        "ru": {
            "phone_login": ("вход по номеру телефона", "войти по номеру телефона", "войти по телефону"),
            "phone_page": ("ваш номер телефона", "введите номер телефона"),
            "country_code": ("код страны", "телефонный код"),
            "phone": ("номер телефона", "ваш номер телефона"),
            "next": ("далее", "продолжить"),
            "code": ("код", "код входа", "код подтверждения"),
            "code_page": ("введите код", "проверьте сообщения в telegram", "мы отправили код", "код подтверждения"),
            "password": ("пароль", "ваш пароль", "введите пароль"),
            "password_page": ("двухэтапная аутентификация", "облачный пароль", "введите пароль", "подсказка для пароля"),
            "submit": ("далее", "продолжить", "отправить", "войти"),
            "main": ("поиск", "архив", "новое сообщение", "избранное", "все чаты"),
        },
    }
    try:
        return tables[lang.strip().lower()]
    except KeyError:
        raise ValueError("TELEGRAM_UI_LANG 必须是 en 或 ru") from None


def safe_name(phone: str) -> str:
    normalized = re.sub(r"[\s().-]", "", phone)
    if re.fullmatch(r"\+?[1-9][0-9]{6,14}", normalized) is None:
        raise ValueError("phone 必须包含国际区号，且总长为 7–15 位数字")
    return normalized.lstrip("+")


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def portable_profile(root: str, name: str) -> str:
    if (
        not name
        or name in {".", ".."}
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or name.endswith((" ", "."))
        or re.fullmatch(
            r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]",
            name.split(".", 1)[0],
            re.IGNORECASE,
        )
    ):
        raise ValueError("name 必须是有效的 Windows 单层目录名")
    profile = Path(root).expanduser().resolve() / name
    if _is_link(profile):
        raise ValueError("profile 目录不能是链接或 junction")
    profile.mkdir(parents=True, exist_ok=True)
    return str(profile)


@contextmanager
def _profile_lock(profile: Path) -> Iterator[None]:
    # 同一工作目录的清理、登录、打包必须串行；系统在进程退出时释放锁。
    lock = profile / ".tdata.lock"
    if _is_link(lock):
        raise ValueError("锁文件不能是链接或 junction")
    with lock.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("此 profile 正在被另一工单使用") from exc
        yield


def _retry(
    proc: subprocess.Popen[bytes],
    deadline: float,
    label: str,
    action: Callable[[], _T],
) -> _T:
    last: Exception | None = None
    for attempt in range(_RETRIES):
        if proc.poll() is not None:
            raise RuntimeError(f"Telegram 进程已退出：{proc.returncode}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            return action()
        except Exception as exc:
            last = exc
        if attempt + 1 < _RETRIES:
            time.sleep(min(_RETRY_INTERVAL, max(0.0, deadline - time.monotonic())))
    # UIA 异常有时包含控件内容，不把可能包含验证码或密码的原文返回给调用方。
    detail = f"（{type(last).__name__}）" if last is not None else ""
    raise TimeoutError(f"{label}：未找到可用控件或操作超时{detail}") from None


def _norm(text: str) -> str:
    return " ".join(text.replace("&", "").casefold().split())


class _Screen:
    def __init__(self, window: Any, texts: dict[str, tuple[str, ...]]) -> None:
        self.window = window
        self.texts = texts
        self.controls: list[tuple[Any, str, str]] = []
        for control in window.descendants():
            try:
                info = control.element_info
                if control.is_visible():
                    self.controls.append((control, _norm(info.name or ""), info.control_type))
            except Exception:
                # Qt 重绘期间，旧的 UIA 元素可能已失效。
                continue

    def matches(self, key: str, types: tuple[str, ...] = ()) -> list[Any]:
        exact: list[Any] = []
        partial: list[Any] = []
        for control, title, kind in self.controls:
            if types and kind not in types:
                continue
            for alias in self.texts[key]:
                needle = _norm(alias)
                if title == needle:
                    exact.append(control)
                    break
                if re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", title):
                    partial.append(control)
                    break
        return exact + partial

    def button(self, key: str) -> Any:
        candidates = self.matches(key, ("Button", "Hyperlink"))
        enabled = [control for control in candidates if control.is_enabled()]
        if not enabled:
            raise LookupError(key)
        return enabled[0]

    def edits(self) -> list[Any]:
        return [
            control
            for control, _, kind in self.controls
            if kind == "Edit" and control.is_enabled()
        ]

    def field(self, key: str) -> Any:
        named = [
            control for control in self.matches(key, ("Edit",)) if control.is_enabled()
        ]
        if len(named) == 1:
            return named[0]
        edits = self.edits()
        if not named and len(edits) == 1:
            return edits[0]
        raise LookupError(key)

    def phase(self) -> str:
        labels = ("Text", "Group", "Pane")
        if self.matches("password", ("Edit",)) or self.matches("password_page", labels):
            return "2fa"
        if self.matches("code", ("Edit",)) or self.matches("code_page", labels):
            return "code"
        if self.matches("phone_login", ("Button", "Hyperlink")):
            return "phone_login"
        if self.matches("phone", ("Edit",)) or self.matches("phone_page", labels):
            return "phone"
        if self.matches("main", ("Edit", "Button", "Text", "MenuItem", "ListItem")):
            return "main"
        return "unknown"


def _window(desktop: Any, pid: int) -> Any:
    # 只枚举新进程的窗口，避免向操作员已有的 Telegram 实例输入凭据。
    windows = [item for item in desktop.windows(process=pid) if item.is_visible()]
    if not windows:
        raise LookupError("未找到 Telegram 窗口")

    def area(item: Any) -> int:
        rect = item.rectangle()
        return rect.width() * rect.height()

    return max(windows, key=area)


def _fill(edit: Any, value: str, *, masked: bool = False) -> None:
    if not masked:
        try:
            edit.set_edit_text(value)
            return
        except Exception:
            pass
    # 不用剪贴板；将 pywinauto 键盘语法字符转为字面字符。
    escaped = "".join(f"{{{char}}}" if char in "+^%~(){}" else char for char in value)
    edit.set_focus()
    edit.type_keys("^a{BACKSPACE}" + escaped, with_spaces=True, vk_packet=True)


def _fill_phone(screen: _Screen, digits: str, country_code: str) -> None:
    edits = screen.edits()
    if len(edits) == 1:
        _fill(edits[0], "+" + digits)
        return
    codes = screen.matches("country_code", ("Edit",))
    phones = screen.matches("phone", ("Edit",))
    if len(codes) == 1 and len(phones) == 1 and codes[0] != phones[0]:
        country, number = codes[0], phones[0]
    elif len(edits) == 2:
        # 拆分界面中，区号输入位于本地号码输入的左侧。
        country, number = sorted(edits, key=lambda item: item.rectangle().left)
    else:
        raise LookupError("手机号输入框")
    prefix = country_code.strip().lstrip("+")
    if re.fullmatch(r"[1-9][0-9]{0,2}", prefix) is None or not digits.startswith(prefix):
        raise ValueError("拆分输入框需要匹配手机号的 TELEGRAM_COUNTRY_CODE")
    if len(digits) <= len(prefix):
        raise ValueError("手机号缺少本地号码")
    _fill(country, "+" + prefix)
    _fill(number, digits[len(prefix):])


def _stop(proc: subprocess.Popen[bytes], desktop: Any) -> None:
    if proc.poll() is not None:
        return
    if desktop is not None:
        try:
            _window(desktop, proc.pid).close()
        except Exception:
            pass
    try:
        proc.wait(timeout=8)
        return
    except subprocess.TimeoutExpired:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _tdata_files(tdata: Path) -> list[Path]:
    if _is_link(tdata) or not tdata.is_dir():
        raise ValueError("未找到普通 tdata 目录")
    files: list[Path] = []
    for base, dirs, names in os.walk(tdata):
        for name in sorted(dirs + names):
            entry = Path(base) / name
            mode = entry.lstat().st_mode
            if _is_link(entry) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError("tdata 中存在链接、junction 或特殊文件")
            if stat.S_ISREG(mode):
                files.append(entry)
    return sorted(files)


def _atomic_text(path: Path, text: str) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def store_tdata(
    session_hex: str,
    phone: str,
    code: str,
    tdata_root: str,
    exe_path: str,
    timeout: int = 120,
) -> dict[str, Any]:
    # 保留调用契约；登录走桌面客户端的验证码流程，不读取或写入 StringSession。
    del session_hex
    step = "login"
    try:
        if os.name != "nt":
            raise RuntimeError("store_tdata 仅支持 Windows")
        if timeout <= 0:
            raise ValueError("timeout 必须为正数")
        digits = safe_name(phone)
        otp = code.strip()
        if re.fullmatch(r"[0-9]+", otp) is None:
            step = "code"
            raise ValueError("code 必须是字符串形式的数字验证码")
        texts = ui_texts(os.getenv("TELEGRAM_UI_LANG", "en"))
        country_code = os.getenv("TELEGRAM_COUNTRY_CODE", "")
        exe = Path(exe_path).expanduser().resolve(strict=True)
        if not exe.is_file():
            raise ValueError("exe_path 必须指向 Telegram 可执行文件")
        from pywinauto import Desktop

        profile = Path(portable_profile(tdata_root, digits))
        tdata = profile / "tdata"
        metadata = profile / _METADATA
        with _profile_lock(profile):
            if _is_link(tdata) or (tdata.exists() and not tdata.is_dir()):
                raise ValueError("现有 tdata 不是普通目录")
            metadata.unlink(missing_ok=True)
            if tdata.exists():
                shutil.rmtree(tdata)
            tdata.mkdir()
            deadline = time.monotonic() + timeout
            proc = subprocess.Popen([str(exe), "-workdir", str(profile)], cwd=str(exe.parent))
            desktop: Any = None
            used_2fa = False
            try:
                # pywinauto 的 UI Automation 后端注册名为 uia，不是 u2。
                desktop = _retry(proc, deadline, "连接 UIA", lambda: Desktop(backend="uia"))

                def screen() -> _Screen:
                    return _Screen(_window(desktop, proc.pid), texts)

                def await_phase(*phases: str) -> _Screen:
                    def read() -> _Screen:
                        current = screen()
                        if current.phase() not in phases:
                            raise LookupError("登录页面尚未切换")
                        return current

                    return _retry(proc, deadline, "/".join(phases), read)

                first = await_phase("phone_login", "phone")
                if first.phase() == "phone_login":
                    _retry(
                        proc, deadline, "切换到手机号登录",
                        lambda: screen().button("phone_login").click_input(),
                    )
                    await_phase("phone")

                def enter_phone() -> None:
                    current = screen()
                    if current.phase() != "phone":
                        raise LookupError("手机号页面")
                    _fill_phone(current, digits, country_code)

                _retry(proc, deadline, "输入手机号", enter_phone)
                _retry(proc, deadline, "提交手机号", lambda: screen().button("next").click_input())

                step = "code"
                await_phase("code")

                def enter_code() -> None:
                    current = screen()
                    if current.phase() != "code":
                        raise LookupError("验证码页面")
                    # 逐键输入以触发 Telegram 的自动提交；不用 ValuePattern 一次写入。
                    _fill(current.field("code"), otp, masked=True)

                _retry(proc, deadline, "输入验证码", enter_code)

                def after_submit(previous: str, *phases: str) -> _Screen:
                    # 部分版本自动提交，另一些版本需要点击提交。先给自动跳转留时间。
                    time.sleep(min(_RETRY_INTERVAL, max(0.0, deadline - time.monotonic())))

                    def maybe_submit() -> None:
                        current = screen()
                        phase = current.phase()
                        if phase in phases:
                            return
                        if phase != previous:
                            raise LookupError("登录页面正在切换")
                        buttons = current.matches("submit", ("Button", "Hyperlink"))
                        for button in buttons:
                            if button.is_enabled():
                                button.click_input()
                                break

                    _retry(proc, deadline, "检查提交状态", maybe_submit)
                    return await_phase(*phases)

                step = "wait_main"
                current = after_submit("code", "2fa", "main")
                if current.phase() == "2fa":
                    step = "2fa"
                    password = os.getenv("TELEGRAM_2FA_PASSWORD", "")
                    if not password or any(ord(char) < 32 for char in password):
                        raise ValueError("需要设置有效的 TELEGRAM_2FA_PASSWORD")

                    def enter_password() -> None:
                        page = screen()
                        if page.phase() != "2fa":
                            raise LookupError("两步验证页面")
                        _fill(page.field("password"), password, masked=True)

                    _retry(proc, deadline, "输入两步验证密码", enter_password)
                    after_submit("2fa", "main")
                    used_2fa = True
                    step = "wait_main"
                # 登录前后窗口标题可能同为 Telegram，使用主界面控件确认切换。
            finally:
                _stop(proc, desktop)

            step = "verify"
            files = _tdata_files(tdata)
            if sum(path.name.casefold() != "key_datas" for path in files) < 3:
                raise ValueError("tdata 中除 key_datas 外不足 3 个文件")
            _atomic_text(metadata, json.dumps({"phone": "+" + digits, "2fa": used_2fa}))
            return {"ok": True, "dir": str(profile), "files": len(files)}
    except Exception as exc:
        return {"ok": False, "step": step, "error": str(exc)}


def pack_tdata(profile_dir: str, out_path: str) -> str:
    profile = Path(profile_dir).expanduser()
    if _is_link(profile) or not profile.is_dir():
        raise ValueError("profile_dir 必须是普通目录")
    profile = profile.resolve()
    tdata = profile / "tdata"
    raw_output = Path(out_path).expanduser()
    if raw_output.suffix.casefold() != ".zip":
        raise ValueError("out_path 必须以 .zip 结尾")
    output = raw_output.parent.resolve() / raw_output.name
    sidecar = output.with_suffix(".txt")
    if output.is_relative_to(tdata) or sidecar.is_relative_to(tdata):
        raise ValueError("输出文件不能位于待打包的 tdata 中")
    output.parent.mkdir(parents=True, exist_ok=True)
    with _profile_lock(profile):
        metadata_path = profile / _METADATA
        if _is_link(metadata_path):
            raise ValueError("profile 元数据不能是链接或 junction")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        phone = "+" + safe_name(metadata["phone"])
        used_2fa = metadata["2fa"]
        if not isinstance(used_2fa, bool):
            raise ValueError("profile 元数据中的 2fa 必须是布尔值")
        files = _tdata_files(tdata)
        if sum(path.name.casefold() != "key_datas" for path in files) < 3:
            raise ValueError("tdata 中除 key_datas 外不足 3 个文件")

        fd, temporary = tempfile.mkstemp(dir=output.parent, prefix=f".{output.name}.")
        os.close(fd)
        try:
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
                for file in files:
                    archive.write(file, file.relative_to(profile).as_posix())
            manifest = zip_manifest(temporary)
            # sidecar 仅记录两步验证状态，不保存密码；摘要用于识别不匹配的 ZIP。
            packed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            text = (
                f"phone={phone}\n"
                f"2fa={'yes' if used_2fa else 'no'}\n"
                f"packed_at={packed_at}\n"
                f"sha256={manifest['sha256']}\n"
            )
            os.replace(temporary, output)
            _atomic_text(sidecar, text)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return out_path


def zip_manifest(path: str) -> dict[str, int | str]:
    # bytes 指交付 ZIP 本身的字节数，而非解压后文件大小之和。
    with Path(path).expanduser().open("rb") as handle:
        with ZipFile(handle, "r") as archive:
            files = sum(not entry.is_dir() for entry in archive.infolist())
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(0)
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return {"files": files, "bytes": size, "sha256": digest}
