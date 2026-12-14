"""td_reg.py — 用 Telegram Desktop 真实客户端注册(自带 reCAPTCHA 窗口), 再导出 tdata。

为什么走这条路:
  MTProto 协议栈注册会撞 403 RECAPTCHA_CHECK_signup, 而 2captcha 对这个 sitekey
  全部返回 ERROR_CAPTCHA_UNSOLVABLE(实测 7 种参数组合, 一分钱没花掉)。
  官方桌面端是 WebView, reCAPTCHA 在客户端里原生可解, 不依赖第三方打码。

流程:
  1. 起 Telegram.exe -workdir <独立目录> (每号一个独立 session)
  2. pywinauto 驱动登录界面: 填号码 -> 等 reCAPTCHA 弹窗 -> 人工点一下(或 --auto 等自动过)
  3. 填验证码 -> 等主界面 -> 关闭 -> tdata 目录即成品

用法:
  python td_reg.py --phone +1667... --code-source hero --order 1217046434
  python td_reg.py --phone +1667... --manual        # 全程人工, 只负责开窗口和收码
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

logger = logging.getLogger("td_reg")

TG_EXE = Path(".build/bin/tdesk/Telegram/Telegram.exe").resolve()
PROFILE_ROOT = Path("data/tdata").resolve()


def safe(phone: str) -> str:
    return phone.lstrip("+").replace(" ", "")


def launch(phone: str) -> tuple[subprocess.Popen, Path]:
    profile = PROFILE_ROOT / safe(phone)
    if profile.exists():
        shutil.rmtree(profile, ignore_errors=True)
    profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([str(TG_EXE), "-workdir", str(profile)])
    logger.info("[TD] 启动 workdir=%s pid=%d", profile, proc.pid)
    return proc, profile


def titles() -> list[str]:
    from pywinauto import Desktop

    out = []
    for w in Desktop(backend="u2").windows():
        try:
            text = w.window_text()
            if text:
                out.append(text)
        except Exception:
            continue
    return out


def wait_window(keywords: tuple[str, ...], timeout: float = 90.0):
    from pywinauto import Desktop

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for w in Desktop(backend="u2").windows():
            try:
                t = (w.window_text() or "").lower()
            except Exception:
                continue
            if any(k.lower() in t for k in keywords):
                return w
        time.sleep(1.0)
    return None


def fill_phone(win, phone: str) -> bool:
    """点 "Log in by phone number" -> 填号码 -> Next。"""
    from pywinauto.keyboard import send_keys

    try:
        btn = win.child_window(title_re=".*Log in by phone.*", control_type="Button")
        btn.click_input()
        time.sleep(1.2)
    except Exception:
        pass
    try:
        edits = win.descendants(control_type="Edit")
        if not edits:
            return False
        edits[0].click_input()
        time.sleep(0.3)
        send_keys("^a{DEL}")
        send_keys(phone.replace("+", ""), with_spaces=True)
        time.sleep(0.5)
        for label in ("Next", "Continue"):
            try:
                win.child_window(title=label, control_type="Button").click_input()
                break
            except Exception:
                continue
        return True
    except Exception as exc:
        logger.error("[TD] 填号码失败: %s", type(exc).__name__)
        return False


def wait_captcha_or_code(timeout: float = 180.0) -> str:
    """等 reCAPTCHA 窗口或验证码输入页。返回 'captcha' / 'code' / 'timeout'。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for t in titles():
            low = t.lower()
            if "recaptcha" in low or "are you a robot" in low or "verify" in low:
                return "captcha"
        for t in titles():
            if "telegram" in t.lower():
                pass
        # 主窗口出现过验证码输入框即视为已下发
        from pywinauto import Desktop

        for w in Desktop(backend="u2").windows():
            try:
                if (w.window_text() or "").lower().find("telegram") < 0:
                    continue
                if w.descendants(control_type="Edit"):
                    return "code"
            except Exception:
                continue
        time.sleep(1.5)
    return "timeout"


def enter_code(code: str) -> bool:
    from pywinauto import Desktop
    from pywinauto.keyboard import send_keys

    for w in Desktop(backend="u2").windows():
        try:
            if "telegram" not in (w.window_text() or "").lower():
                continue
            edits = w.descendants(control_type="Edit")
            if not edits:
                continue
            edits[0].click_input()
            time.sleep(0.2)
            send_keys("^a{DEL}")
            for ch in code:
                send_keys(ch, with_spaces=True)
                time.sleep(0.12)
            time.sleep(0.6)
            for label in ("Next", "Sign in", "Continue"):
                try:
                    w.child_window(title=label, control_type="Button").click_input()
                    return True
                except Exception:
                    continue
            return True
        except Exception:
            continue
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phone", required=True)
    ap.add_argument("--code", default="", help="直接给验证码")
    ap.add_argument("--order", default="", help="hero-sms 订单 id, 自动等码")
    ap.add_argument("--manual", action="store_true", help="只开窗口, 人工完成")
    ap.add_argument("--timeout", type=float, default=300)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")

    if not TG_EXE.is_file():
        print(f"缺少 Telegram.exe: {TG_EXE}", file=sys.stderr)
        return 2

    proc, profile = launch(a.phone)
    try:
        win = wait_window(("telegram",), 90)
        if win is None:
            print("未找到 Telegram 窗口", file=sys.stderr)
            return 3
        logger.info("[TD] 主窗口: %r", win.window_text())
        if not fill_phone(win, a.phone):
            logger.warning("[TD] 自动填号失败, 请在窗口里手动输入")

        state = wait_captcha_or_code(min(a.timeout, 180))
        logger.info("[TD] 当前阶段: %s", state)
        if state == "captcha":
            logger.info("[TD] reCAPTCHA 窗口已出现 —— 在窗口里点一下即可, 等待人工完成")
            # 等窗口消失或出现验证码输入框
            for _ in range(60):
                time.sleep(2)
                if wait_captcha_or_code(5) == "code":
                    break

        if a.code:
            ok = enter_code(a.code)
            logger.info("[TD] 填码 %s", "成功" if ok else "失败")
        elif a.order and not a.manual:
            from sms_hero import HeroSms
            from config import CFG

            async def get_code():
                p = HeroSms(CFG.hero_key)
                try:
                    return await p.wait_code(a.order, timeout=int(a.timeout))
                finally:
                    await p.close()

            code = asyncio.run(get_code())
            logger.info("[TD] 平台验证码: %s", code)
            if code:
                enter_code(code)

        if a.manual or not (a.code or a.order):
            logger.info("[TD] 人工模式: 请在窗口里完成登录, 完成后按回车")
            input()

        # 校验 tdata
        tdata = profile / "tdata"
        files = list(tdata.rglob("*")) if tdata.is_dir() else []
        logger.info("[TD] tdata 文件数: %d -> %s", len(files), tdata)
        print(json.dumps({"phone": a.phone, "profile": str(profile),
                          "tdata": str(tdata), "files": len(files)}, ensure_ascii=False))
        return 0 if files else 4
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())