from __future__ import annotations

import errno
import json
import locale
import os
import time
from dataclasses import dataclass, field
from hashlib import blake2s
from pathlib import Path
from typing import Callable, TypeVar

from dotenv import dotenv_values

T = TypeVar("T")

_DEVICE_KEYS = frozenset(
    ("device_model", "system_version", "app_version", "lang_code", "system_lang_code")
)
_SUPPORTED_LANGS = frozenset(("en", "ru", "id", "hi", "vi", "th", "tl"))
_LANG_ALIASES = {"fil": "tl", "in": "id"}
_LANGUAGE_PRIORITY = ("ru", "id", "hi", "vi", "th", "tl", "en")


def _default_devices() -> list[dict]:
    return [
        {
            "device_model": "Pixel 8",
            "system_version": "Android 14",
            "app_version": "11.8.0",
            "lang_code": "en",
            "system_lang_code": "en",
        },
        {
            "device_model": "Samsung Galaxy A54",
            "system_version": "Android 14",
            "app_version": "11.8.0",
            "lang_code": "en",
            "system_lang_code": "en",
        },
        {
            "device_model": "Redmi Note 12",
            "system_version": "Android 13",
            "app_version": "11.8.0",
            "lang_code": "en",
            "system_lang_code": "en",
        },
    ]


@dataclass(slots=True)
class Config:
    # APK 随附的公开应用标识；部署密钥和服务令牌由环境变量注入。
    # Telegram Android 官方标识(2040): 用 api_id=6(Desktop) 注册会强制 signup reCAPTCHA,
    # 换 2040 后同样号码直接返回 SentCode, 不弹验证码。实测见 apiid_matrix.py。
    api_id: int = 2040
    api_hash: str = "b18441a1ff607e10a989891a5462e627"
    device_profiles: list[dict] = field(default_factory=_default_devices)
    db_path: str = "data/shop.db"
    session_dir: str = "data/sessions"
    tdata_dir: str = "data/tdata"
    proxy_file: str = "data/proxies.txt"
    workers: int = 8
    per_ip_daily: int = 2
    sms_provider: str = "herosms"
    fivesim_token: str = ""
    smspool_key: str = ""
    smsactivate_key: str = ""
    hero_key: str = ""
    sms_timeout: int = 180
    reg_jitter: tuple[int, int] = (30, 120)
    twofa_prefix: str = "TG2FA"
    deliver_secret: str = "[CARD_SITE_SHARED_SECRET]"
    deliver_base: str = "http://127.0.0.1:8000"
    ready_after_hours: int = 72
    warm_channels: str = "durov,telegram"
    warm_first_name: str = "Alex"
    warm_concurrency: int = 2
    recheck_timeout: int = 30

    # sms.py 按 <provider>_token 取密钥, 这里和 xxx_key 字段对齐
    @property
    def smsactivate_token(self) -> str:
        return self.smsactivate_key

    def pick_device(self, country: str) -> dict:
        return pick_device(country)


def load_dotenv_if_any() -> None:
    """读取当前工作目录的 .env；文件不存在时静默跳过。"""
    path = Path(".env")
    try:
        with path.open(encoding="utf-8") as stream:
            values = dotenv_values(stream=stream)
    except FileNotFoundError:
        return
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"无法读取 {path}") from exc

    # 环境变量优先，大小写别名也不能被 .env 覆盖。
    existing = {key.upper() for key in os.environ}
    for key in sorted(values, key=lambda name: (name != name.upper(), name)):
        value = values[key]
        canonical = key.upper()
        if canonical not in existing and value is not None:
            os.environ.setdefault(key, value)
            existing.add(canonical)


def _read(name: str, default: T, parse: Callable[[str], T]) -> T:
    raw = os.environ.get(name.upper())
    if raw is None:
        raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return parse(raw)
    except (ValueError, TypeError) as exc:
        # 不在错误信息中回显原值，防止密钥进入日志。
        raise ValueError(f"配置项 {name.upper()} 无效") from exc


def _nonempty(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise ValueError("不能为空")
    return value


def _path(raw: str) -> str:
    value = _nonempty(raw)
    if "\x00" in value:
        raise ValueError("路径包含空字符")
    return str(Path(value).expanduser())


def _nonnegative(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise ValueError("必须是非负整数")
    return value


def _positive(raw: str) -> int:
    value = _nonnegative(raw)
    if value == 0:
        raise ValueError("必须是正整数")
    return value


def _provider(raw: str) -> str:
    value = raw.strip().lower()
    if value not in {"herosms", "hero", "5sim", "smspool", "smsactivate"}:
        raise ValueError("仅接受 herosms、5sim、smspool 或 smsactivate")
    return value


def _jitter(raw: str) -> tuple[int, int]:
    parts = raw.split(",")
    if len(parts) != 2:
        raise ValueError("格式为 最小秒数,最大秒数")
    low, high = map(_nonnegative, parts)
    if low > high:
        raise ValueError("最小秒数不能大于最大秒数")
    return low, high


def _profiles(raw: str) -> list[dict]:
    try:
        profiles = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("设备配置必须是合法 JSON") from None

    if not isinstance(profiles, list) or not profiles:
        raise ValueError("设备配置必须是非空 JSON 数组")
    for profile in profiles:
        if not isinstance(profile, dict) or not _DEVICE_KEYS.issubset(profile):
            raise ValueError("设备配置缺少必填字段")
        if any(
            not isinstance(profile[key], str) or not profile[key].strip()
            for key in _DEVICE_KEYS
        ):
            raise ValueError("设备必填字段必须是非空字符串")
    return profiles


def _mkdir(path: Path) -> None:
    transient = {errno.EINTR, errno.EAGAIN, errno.EBUSY}
    for attempt in range(3):
        try:
            # 多个进程可以同时创建目录；同名普通文件仍会报错。
            path.mkdir(parents=True, exist_ok=True)
            return
        except OSError as exc:
            if exc.errno not in transient or attempt == 2:
                raise RuntimeError(f"无法创建配置目录：{path}") from exc
            time.sleep(0.05 * 2**attempt)


def _load_config() -> Config:
    load_dotenv_if_any()
    defaults = Config()
    cfg = Config(
        api_id=_read("api_id", defaults.api_id, _positive),
        api_hash=_read("api_hash", defaults.api_hash, _nonempty),
        device_profiles=_read("device_profiles", defaults.device_profiles, _profiles),
        db_path=_read("db_path", defaults.db_path, _path),
        session_dir=_read("session_dir", defaults.session_dir, _path),
        tdata_dir=_read("tdata_dir", defaults.tdata_dir, _path),
        proxy_file=_read("proxy_file", defaults.proxy_file, _path),
        workers=_read("workers", defaults.workers, _positive),
        per_ip_daily=_read("per_ip_daily", defaults.per_ip_daily, _nonnegative),
        sms_provider=_read("sms_provider", defaults.sms_provider, _provider),
        fivesim_token=_read("fivesim_token", defaults.fivesim_token, str.strip),
        smspool_key=_read("smspool_key", defaults.smspool_key, str.strip),
        smsactivate_key=_read("smsactivate_key", defaults.smsactivate_key, str.strip),
        hero_key=_read("hero_key", defaults.hero_key, str.strip),
        sms_timeout=_read("sms_timeout", defaults.sms_timeout, _positive),
        reg_jitter=_read("reg_jitter", defaults.reg_jitter, _jitter),
        twofa_prefix=_read("twofa_prefix", defaults.twofa_prefix, _nonempty),
        deliver_secret=_read("deliver_secret", defaults.deliver_secret, _nonempty),
        deliver_base=_read("deliver_base", defaults.deliver_base, _nonempty),
        ready_after_hours=_read(
            "ready_after_hours", defaults.ready_after_hours, _nonnegative
        ),
        warm_channels=_read("warm_channels", defaults.warm_channels, _nonempty),
        warm_first_name=_read("warm_first_name", defaults.warm_first_name, _nonempty),
        warm_concurrency=_read("warm_concurrency", defaults.warm_concurrency, _positive),
        recheck_timeout=_read("recheck_timeout", defaults.recheck_timeout, _positive),
    )

    # 文件路径只创建父目录，不提前创建数据库或代理清单文件。
    directories = (
        Path(cfg.db_path).parent,
        Path(cfg.session_dir),
        Path(cfg.tdata_dir),
        Path(cfg.proxy_file).parent,
    )
    for directory in dict.fromkeys(directories):
        _mkdir(directory)
    return cfg


def _country_languages() -> dict[str, str]:
    candidates: dict[str, set[str]] = {}
    for name in locale.windows_locale.values():
        language, _, region = name.partition("_")
        language = _LANG_ALIASES.get(language.lower(), language.lower())
        if len(region) == 2 and language in _SUPPORTED_LANGS:
            candidates.setdefault(region.upper(), set()).add(language)

    return {
        region: next(lang for lang in _LANGUAGE_PRIORITY if lang in languages)
        for region, languages in candidates.items()
    }


_COUNTRY_LANGS = _country_languages()
CFG = _load_config()


def pick_device(country: str) -> dict:
    """接受大小写不敏感的 ISO 3166-1 两位国家码。"""
    region = country.strip().upper()
    language = _COUNTRY_LANGS.get(region, "en")

    # 同一国家稳定选中同一套配置；返回副本，避免修改全局配置。
    bucket = region if region in _COUNTRY_LANGS else ""
    digest = blake2s(bucket.encode("ascii"), digest_size=4).digest()
    index = int.from_bytes(digest, "big") % len(CFG.device_profiles)
    profile = CFG.device_profiles[index].copy()
    profile["lang_code"] = language
    profile["system_lang_code"] = f"{language}-{region}" if bucket else language
    return profile
