"""
L1-PC-024《串口调试助手上位机》会话配置、快捷预设与通道告警阈值持久化模块。

设计原则：
1. 本模块仅依赖 Python 标准库与 `core.models`，严格保持 `core/` 层零反向依赖。
2. 所有字段均经过严格类型与取值范围校验（白名单 + 有限浮点检验），
   即便 `user_settings.json` 被手动改坏、截断或类型错乱，启动时也绝不崩溃并自动回退安全默认值。
3. 落盘采用同目录临时文件 + `os.replace()` 原子替换，防止异常断电或并发退出产生半截损坏文件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import threading
from typing import Any, Dict, FrozenSet, List, Optional

from core.models import VIRTUAL_MCU_PORT

DEFAULT_SETTINGS_FILENAME: str = "user_settings.json"

_VALID_BYTESIZES: FrozenSet[int] = frozenset({5, 6, 7, 8})
_VALID_PARITIES: FrozenSet[str] = frozenset({"N", "E", "O", "M", "S"})
_VALID_STOPBITS: FrozenSet[float] = frozenset({1.0, 1.5, 2.0})
_VALID_PROTOCOL_MODES: FrozenSet[str] = frozenset({"auto", "binary", "csv"})
_VALID_ENCODINGS: FrozenSet[str] = frozenset({"utf-8", "gbk"})
_VALID_THEME_MODES: FrozenSet[str] = frozenset({"system", "light", "dark"})
_VALID_TARGET_FPS: FrozenSet[int] = frozenset({30, 60})
_VALID_DIR_FILTERS: FrozenSet[str] = frozenset({"all", "rx", "tx"})
_VALID_ESP_RESET_MODES: FrozenSet[str] = frozenset({"auto", "classic", "usb_jtag"})

_MIN_BAUDRATE: int = 300
_MAX_BAUDRATE: int = 12_000_000
_MAX_CUSTOM_PRESETS: int = 16
_THRESHOLD_CHANNEL_COUNT: int = 4


def get_default_settings_path() -> Path:
    """返回项目根目录下的默认用户配置文件路径 (`<repo_root>/user_settings.json`)。"""
    return Path(__file__).resolve().parent.parent / DEFAULT_SETTINGS_FILENAME


def _default_custom_presets() -> List[Dict[str, Any]]:
    """返回 2 组标准自定义快捷发送预设（与终端面板出厂默认槽位一致）。"""
    return [
        {
            "label": "自定义1",
            "payload": "AT+INFO?",
            "hex_mode": False,
            "append_crlf": True,
        },
        {
            "label": "自定义2",
            "payload": "AA 55 10 02 4F 4B DF 0D 0A",
            "hex_mode": True,
            "append_crlf": False,
        },
    ]


def _default_thresholds() -> List[Dict[str, Any]]:
    """返回 4 通道默认未启用的告警阈值配置。"""
    return [
        {"enabled": False, "low": None, "high": None}
        for _ in range(_THRESHOLD_CHANNEL_COUNT)
    ]


def _sanitize_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _opt_bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return bool(value)
    return None


def _sanitize_int(
    value: Any,
    default: int,
    *,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
    allowed: Optional[FrozenSet[int]] = None,
) -> int:
    if isinstance(value, bool) or value is None:
        return default
    parsed: int
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return default
        parsed = int(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        try:
            parsed = int(stripped)
        except ValueError:
            return default
    else:
        return default

    if allowed is not None and parsed not in allowed:
        return default
    if min_val is not None and parsed < min_val:
        return default
    if max_val is not None and parsed > max_val:
        return default
    return parsed


def _sanitize_optional_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            fval = float(stripped)
        except ValueError:
            return None
    else:
        return None
    return fval if math.isfinite(fval) else None


def _sanitize_stopbits(value: Any, default: float = 1.0) -> float:
    fval = _sanitize_optional_float(value)
    if fval is None or fval not in _VALID_STOPBITS:
        return default
    return fval


def _sanitize_choice(
    value: Any,
    allowed: FrozenSet[str],
    default: str,
    *,
    upper: bool = False,
) -> str:
    if not isinstance(value, str):
        return default
    cleaned = value.strip()
    cleaned = cleaned.upper() if upper else cleaned.lower()
    return cleaned if cleaned in allowed else default


def _sanitize_encoding(value: Any, default: str = "utf-8") -> str:
    if not isinstance(value, str):
        return default
    cleaned = value.strip().lower()
    if cleaned in ("utf-8", "utf8"):
        return "utf-8"
    if cleaned in ("gbk", "gb2312", "gb18030"):
        return "gbk"
    return default


def _sanitize_port(value: Any, default: str = VIRTUAL_MCU_PORT) -> str:
    if not isinstance(value, str):
        return default
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 128:
        return default
    return cleaned


def _sanitize_custom_presets(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return _default_custom_presets()

    cleaned: List[Dict[str, Any]] = []
    for item in value:
        if len(cleaned) >= _MAX_CUSTOM_PRESETS:
            break
        if not isinstance(item, dict):
            continue
        raw_label = item.get("label")
        label = (
            raw_label.strip()[:32]
            if isinstance(raw_label, str) and raw_label.strip()
            else f"自定义{len(cleaned) + 1}"
        )
        raw_payload = item.get("payload")
        payload = raw_payload if isinstance(raw_payload, str) else ""
        hex_mode = _sanitize_bool(item.get("hex_mode"), False)
        append_crlf = _sanitize_bool(item.get("append_crlf"), False)
        cleaned.append(
            {
                "label": label,
                "payload": payload,
                "hex_mode": hex_mode,
                "append_crlf": append_crlf,
            }
        )

    return cleaned if cleaned else _default_custom_presets()


@dataclass
class ChannelThreshold:
    """单个传感器通道的上下限告警阈值配置。"""

    enabled: bool = False
    low: Optional[float] = None
    high: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "low": _sanitize_optional_float(self.low),
            "high": _sanitize_optional_float(self.high),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ChannelThreshold":
        if isinstance(data, cls):
            return cls(
                enabled=bool(data.enabled),
                low=_sanitize_optional_float(data.low),
                high=_sanitize_optional_float(data.high),
            )
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=_sanitize_bool(data.get("enabled"), False),
            low=_sanitize_optional_float(data.get("low")),
            high=_sanitize_optional_float(data.get("high")),
        )


def _sanitize_thresholds(value: Any) -> List[Dict[str, Any]]:
    items = value if isinstance(value, list) else []
    result: List[Dict[str, Any]] = []
    for idx in range(_THRESHOLD_CHANNEL_COUNT):
        if idx < len(items):
            result.append(ChannelThreshold.from_dict(items[idx]).to_dict())
        else:
            result.append(ChannelThreshold().to_dict())
    return result


@dataclass
class AppSettings:
    """上位机用户偏好与会话持久化模型（串口配置 + 界面偏好 + 快捷预设 + 4 通道阈值）。"""

    port: str = VIRTUAL_MCU_PORT
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"
    stopbits: float = 1.0
    rtscts: bool = False
    dtr: Optional[bool] = None
    rts: Optional[bool] = None
    auto_reconnect: bool = True
    protocol_mode: str = "auto"
    encoding: str = "utf-8"
    theme_mode: str = "system"
    target_fps: int = 60
    terminal_sample_5hz: bool = True
    terminal_dir_filter: str = "all"
    esp_reset_mode: str = "auto"
    custom_presets: List[Dict[str, Any]] = field(
        default_factory=_default_custom_presets
    )
    thresholds: List[Dict[str, Any]] = field(default_factory=_default_thresholds)

    def to_dict(self) -> Dict[str, Any]:
        """序列化为可安全落盘的纯 JSON 字典（执行字段校验与深拷贝隔离）。"""
        return {
            "port": _sanitize_port(self.port),
            "baudrate": _sanitize_int(
                self.baudrate,
                115200,
                min_val=_MIN_BAUDRATE,
                max_val=_MAX_BAUDRATE,
            ),
            "bytesize": _sanitize_int(self.bytesize, 8, allowed=_VALID_BYTESIZES),
            "parity": _sanitize_choice(
                self.parity, _VALID_PARITIES, "N", upper=True
            ),
            "stopbits": _sanitize_stopbits(self.stopbits, 1.0),
            "rtscts": _sanitize_bool(self.rtscts, False),
            "dtr": _opt_bool(self.dtr),
            "rts": _opt_bool(self.rts),
            "auto_reconnect": _sanitize_bool(self.auto_reconnect, True),
            "protocol_mode": _sanitize_choice(
                self.protocol_mode, _VALID_PROTOCOL_MODES, "auto"
            ),
            "encoding": _sanitize_encoding(self.encoding, "utf-8"),
            "theme_mode": _sanitize_choice(
                self.theme_mode, _VALID_THEME_MODES, "system"
            ),
            "target_fps": _sanitize_int(
                self.target_fps, 60, allowed=_VALID_TARGET_FPS
            ),
            "terminal_sample_5hz": _sanitize_bool(self.terminal_sample_5hz, True),
            "terminal_dir_filter": _sanitize_choice(
                self.terminal_dir_filter, _VALID_DIR_FILTERS, "all"
            ),
            "esp_reset_mode": _sanitize_choice(
                self.esp_reset_mode, _VALID_ESP_RESET_MODES, "auto"
            ),
            "custom_presets": _sanitize_custom_presets(self.custom_presets),
            "thresholds": _sanitize_thresholds(self.thresholds),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppSettings":
        """从字典构造并逐字段严格清洗，任何缺失或非法值均自动回退为安全默认配置。"""
        if not isinstance(data, dict):
            return cls()
        return cls(
            port=_sanitize_port(data.get("port")),
            baudrate=_sanitize_int(
                data.get("baudrate"),
                115200,
                min_val=_MIN_BAUDRATE,
                max_val=_MAX_BAUDRATE,
            ),
            bytesize=_sanitize_int(
                data.get("bytesize"), 8, allowed=_VALID_BYTESIZES
            ),
            parity=_sanitize_choice(
                data.get("parity"), _VALID_PARITIES, "N", upper=True
            ),
            stopbits=_sanitize_stopbits(data.get("stopbits"), 1.0),
            rtscts=_sanitize_bool(data.get("rtscts"), False),
            dtr=_opt_bool(data.get("dtr")),
            rts=_opt_bool(data.get("rts")),
            auto_reconnect=_sanitize_bool(data.get("auto_reconnect"), True),
            protocol_mode=_sanitize_choice(
                data.get("protocol_mode"), _VALID_PROTOCOL_MODES, "auto"
            ),
            encoding=_sanitize_encoding(data.get("encoding"), "utf-8"),
            theme_mode=_sanitize_choice(
                data.get("theme_mode"), _VALID_THEME_MODES, "system"
            ),
            target_fps=_sanitize_int(
                data.get("target_fps"), 60, allowed=_VALID_TARGET_FPS
            ),
            terminal_sample_5hz=_sanitize_bool(
                data.get("terminal_sample_5hz"), True
            ),
            terminal_dir_filter=_sanitize_choice(
                data.get("terminal_dir_filter"), _VALID_DIR_FILTERS, "all"
            ),
            esp_reset_mode=_sanitize_choice(
                data.get("esp_reset_mode"), _VALID_ESP_RESET_MODES, "auto"
            ),
            custom_presets=_sanitize_custom_presets(data.get("custom_presets")),
            thresholds=_sanitize_thresholds(data.get("thresholds")),
        )


def load_settings(path: Optional[str | Path] = None) -> AppSettings:
    """加载 JSON 配置文件；文件不存在、权限受限或 JSON 损坏时安全返回默认 AppSettings。"""
    target_path = Path(path) if path is not None else get_default_settings_path()
    try:
        if not target_path.is_file():
            return AppSettings()
        raw_text = target_path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
        return AppSettings()

    if not isinstance(parsed, dict):
        return AppSettings()
    return AppSettings.from_dict(parsed)


def save_settings(
    settings: AppSettings,
    path: Optional[str | Path] = None,
) -> Path:
    """
    将 AppSettings 以原子替换（`.tmp` + `os.replace`）安全落盘，返回目标路径。
    若磁盘只读或权限不足则优雅清理临时文件而不引发未捕获崩溃。
    """
    target_path = Path(path) if path is not None else get_default_settings_path()
    if isinstance(settings, AppSettings):
        payload_dict = settings.to_dict()
    elif isinstance(settings, dict):
        payload_dict = AppSettings.from_dict(settings).to_dict()
    else:
        payload_dict = AppSettings().to_dict()

    serialized = json.dumps(payload_dict, ensure_ascii=False, indent=2) + "\n"
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )

    try:
        if target_path.parent and not target_path.parent.exists():
            target_path.parent.mkdir(parents=True, exist_ok=True)
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fp:
            fp.write(serialized)
            fp.flush()
        os.replace(tmp_path, target_path)
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
    return target_path
