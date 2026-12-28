"""Vendor SNMP OID profiles (mainstream + domestic/Xinchuang) and custom OID profile loader."""
from __future__ import annotations

import json
import logging
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

from app.core.snmp_inspection.readonly_guard import validate_custom_profile_raw

_logger = logging.getLogger("network_monitor.snmp_inspection")

# Built-in vendor profiles keyed by enterprise OID prefix under 1.3.6.1.4.1.
# More specific prefixes (e.g. Huawei iBMC 2011.2.235.) are matched before
# shorter prefixes (Huawei VRP 2011.) via longest-prefix matching.
VENDOR_PROFILES: list[dict[str, Any]] = [
    {
        "id": "huawei_ibmc",
        "label": "华为服务器 (Huawei iBMC)",
        "category": "bmc",
        "enterprise_prefixes": ("1.3.6.1.4.1.2011.2.235.",),
        "keywords": ("ibmc", "fusionserver", "taishan"),
        "cpu_oids": ("1.3.6.1.4.1.2011.2.235.1.1.1.24",),
        "mem_oids": ("1.3.6.1.4.1.2011.2.235.1.1.1.25",),
        "temp_oids": ("1.3.6.1.4.1.2011.2.235.1.1.26.50.1.3",),
        "fan_status_oids": ("1.3.6.1.4.1.2011.2.235.1.1.8.50.1.4",),
        "fan_ok_values": (1, 2),
        "psu_status_oids": ("1.3.6.1.4.1.2011.2.235.1.1.6.50.1.7",),
        "psu_ok_values": (1, 2),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
    {
        "id": "huawei",
        "label": "华为 (Huawei VRP)",
        "category": "switch",
        "enterprise_prefixes": ("1.3.6.1.4.1.2011.",),
        "keywords": ("huawei", "vrp", "versatile routing platform"),
        "cpu_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.1.1.5",),
        "mem_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.1.1.7",),
        "temp_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.1.1.11",),
        "fan_status_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.10.1.7",),
        "fan_ok_values": (1,),
        "psu_status_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.18.1.6",),
        "psu_ok_values": (1,),
        "ddm_rx_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.3.1.8",),
        "ddm_tx_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.3.1.9",),
        "ddm_scale": 0.01,
    },
    {
        "id": "h3c",
        "label": "华三 (H3C Comware)",
        "category": "switch",
        "enterprise_prefixes": ("1.3.6.1.4.1.25506.", "1.3.6.1.4.1.2011.10."),
        "keywords": ("h3c", "comware"),
        "cpu_oids": ("1.3.6.1.4.1.25506.2.6.1.1.1.1.6",),
        "mem_oids": ("1.3.6.1.4.1.25506.2.6.1.1.1.1.8",),
        "temp_oids": ("1.3.6.1.4.1.25506.2.6.1.1.1.1.12",),
        "absent_values": (3, 4),  # not installed, not supported: an empty slot is no fault
        "fan_status_oids": ("1.3.6.1.4.1.25506.8.35.9.1.1.1.2",),
        "fan_ok_values": (1,),
        "psu_status_oids": ("1.3.6.1.4.1.25506.8.35.9.1.2.1.2",),
        "psu_ok_values": (1,),
        "ddm_rx_oids": ("1.3.6.1.4.1.25506.2.70.1.1.1.12",),
        "ddm_tx_oids": ("1.3.6.1.4.1.25506.2.70.1.1.1.9",),
        "ddm_scale": 0.01,
    },
    {
        "id": "cisco",
        "label": "思科 (Cisco IOS/NX-OS)",
        "category": "switch",
        "enterprise_prefixes": ("1.3.6.1.4.1.9.",),
        "keywords": ("cisco", "nx-os", "ios software"),
        "cpu_oids": (
            "1.3.6.1.4.1.9.9.109.1.1.1.1.8",
            "1.3.6.1.4.1.9.9.109.1.1.1.1.5",
        ),
        "mem_oids": (),
        "temp_oids": ("1.3.6.1.4.1.9.9.13.1.3.1.3",),
        "absent_values": (5,),  # notPresent: an empty slot is no fault
        "fan_status_oids": ("1.3.6.1.4.1.9.9.13.1.4.1.3",),
        "fan_ok_values": (1,),
        "psu_status_oids": ("1.3.6.1.4.1.9.9.13.1.5.1.3",),
        "psu_ok_values": (1,),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.1,
    },
    {
        "id": "ruijie",
        "label": "锐捷 (Ruijie RGOS)",
        "category": "switch",
        "enterprise_prefixes": ("1.3.6.1.4.1.4881.",),
        "keywords": ("ruijie", "rgos", "star-net"),
        "cpu_oids": (
            "1.3.6.1.4.1.4881.1.1.10.2.36.1.1.2",
            "1.3.6.1.4.1.4881.1.1.10.2.36.1.1.1",
        ),
        "mem_oids": (
            "1.3.6.1.4.1.4881.1.1.10.2.35.1.1.1.3",
            "1.3.6.1.4.1.4881.1.1.10.2.35.1.1.1.2",
        ),
        "temp_oids": ("1.3.6.1.4.1.4881.1.1.10.2.1.1.23.1.3",),
        "fan_status_oids": ("1.3.6.1.4.1.4881.1.1.10.2.1.1.24.1.2",),
        "fan_ok_values": (1, 2),
        "psu_status_oids": ("1.3.6.1.4.1.4881.1.1.10.2.1.1.25.1.2",),
        "psu_ok_values": (1, 2),
        "ddm_rx_oids": ("1.3.6.1.4.1.4881.1.1.10.2.105.1.1.1.30",),
        "ddm_tx_oids": ("1.3.6.1.4.1.4881.1.1.10.2.105.1.1.1.26",),
        "ddm_scale": 0.01,
    },
    {
        "id": "zte",
        "label": "中兴 (ZTE ZXR10)",
        "category": "switch",
        "enterprise_prefixes": ("1.3.6.1.4.1.3902.",),
        "keywords": ("zte", "zxr10", "zxros"),
        "cpu_oids": (
            "1.3.6.1.4.1.3902.3.3.1.1.12",
            "1.3.6.1.4.1.3902.15.2.30.1.3",
        ),
        "mem_oids": (
            "1.3.6.1.4.1.3902.3.3.1.1.11",
            "1.3.6.1.4.1.3902.15.2.30.1.5",
        ),
        "temp_oids": ("1.3.6.1.4.1.3902.3.3.1.1.13",),
        "fan_status_oids": ("1.3.6.1.4.1.3902.3.3.1.1.9",),
        "fan_ok_values": (1,),
        "psu_status_oids": ("1.3.6.1.4.1.3902.3.3.1.1.8",),
        "psu_ok_values": (1,),
        "ddm_rx_oids": ("1.3.6.1.4.1.3902.3.103.13.1.1.7",),
        "ddm_tx_oids": ("1.3.6.1.4.1.3902.3.103.13.1.1.6",),
        "ddm_scale": 0.01,
    },
    {
        "id": "maipu",
        "label": "迈普 (Maipu MyPower)",
        "category": "switch",
        "enterprise_prefixes": ("1.3.6.1.4.1.5651.",),
        "keywords": ("maipu", "mypower", "迈普"),
        "cpu_oids": (
            "1.3.6.1.4.1.5651.3.600.10.1.1.2",
            "1.3.6.1.4.1.5651.3.20.1.1.3.5",
        ),
        "mem_oids": ("1.3.6.1.4.1.5651.3.600.10.1.1.3",),
        "temp_oids": ("1.3.6.1.4.1.5651.3.600.10.1.1.4",),
        "fan_status_oids": ("1.3.6.1.4.1.5651.3.600.10.1.1.6",),
        "fan_ok_values": (1,),
        "psu_status_oids": ("1.3.6.1.4.1.5651.3.600.10.1.1.5",),
        "psu_ok_values": (1,),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
    {
        "id": "sangfor",
        "label": "深信服 (Sangfor AF/AC/AD)",
        "category": "firewall",
        "enterprise_prefixes": ("1.3.6.1.4.1.35047.",),
        "keywords": ("sangfor", "深信服"),
        "cpu_oids": ("1.3.6.1.4.1.35047.1.3",),
        "mem_oids": ("1.3.6.1.4.1.35047.1.4",),
        "temp_oids": ("1.3.6.1.4.1.35047.1.14",),
        "fan_status_oids": ("1.3.6.1.4.1.35047.1.15",),
        "fan_ok_values": (1, 0),
        "psu_status_oids": ("1.3.6.1.4.1.35047.1.16",),
        "psu_ok_values": (1, 0),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
    {
        "id": "qianxin",
        "label": "奇安信 / 网神 (QiAnXin / Legendsec)",
        "category": "firewall",
        "enterprise_prefixes": ("1.3.6.1.4.1.51946.", "1.3.6.1.4.1.15227."),
        "keywords": ("qianxin", "legendsec", "secgate", "网神", "奇安信"),
        "cpu_oids": (
            "1.3.6.1.4.1.51946.1.1.1",
            "1.3.6.1.4.1.15227.1.3.1.1.1",
        ),
        "mem_oids": (
            "1.3.6.1.4.1.51946.1.1.2",
            "1.3.6.1.4.1.15227.1.3.1.1.2",
        ),
        "temp_oids": ("1.3.6.1.4.1.15227.1.3.1.1.3",),
        "fan_status_oids": (),
        "fan_ok_values": (1,),
        "psu_status_oids": (),
        "psu_ok_values": (1,),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
    {
        "id": "venustech",
        "label": "启明星辰 (Venustech)",
        "category": "firewall",
        "enterprise_prefixes": ("1.3.6.1.4.1.25882.",),
        "keywords": ("venustech", "venus", "天清", "启明星辰"),
        "cpu_oids": ("1.3.6.1.4.1.25882.2.1.1.2",),
        "mem_oids": ("1.3.6.1.4.1.25882.2.1.1.3",),
        "temp_oids": ("1.3.6.1.4.1.25882.2.1.1.4",),
        "fan_status_oids": (),
        "fan_ok_values": (1,),
        "psu_status_oids": (),
        "psu_ok_values": (1,),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
    {
        "id": "topsec",
        "label": "天融信 (Topsec NGFW)",
        "category": "firewall",
        "enterprise_prefixes": ("1.3.6.1.4.1.14331.",),
        "keywords": ("topsec", "topgate", "天融信"),
        "cpu_oids": (
            "1.3.6.1.4.1.14331.5.5.1.4.5",
            "1.3.6.1.4.1.14331.5.5.1.4.1",
        ),
        "mem_oids": ("1.3.6.1.4.1.14331.5.5.1.4.6",),
        "temp_oids": ("1.3.6.1.4.1.14331.5.5.1.4.10",),
        "fan_status_oids": (),
        "fan_ok_values": (1,),
        "psu_status_oids": (),
        "psu_ok_values": (1,),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
    {
        "id": "hillstone",
        "label": "山石网科 (Hillstone StoneOS)",
        "category": "firewall",
        "enterprise_prefixes": ("1.3.6.1.4.1.28557.",),
        "keywords": ("hillstone", "stoneos", "山石"),
        "cpu_oids": ("1.3.6.1.4.1.28557.2.2.1.3",),
        "mem_oids": ("1.3.6.1.4.1.28557.2.2.1.4",),
        "temp_oids": ("1.3.6.1.4.1.28557.2.2.1.7",),
        "fan_status_oids": ("1.3.6.1.4.1.28557.2.2.1.8",),
        "fan_ok_values": (1,),
        "psu_status_oids": ("1.3.6.1.4.1.28557.2.2.1.9",),
        "psu_ok_values": (1,),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
    {
        "id": "dptech",
        "label": "迪普科技 (DPTech)",
        "category": "firewall",
        "enterprise_prefixes": ("1.3.6.1.4.1.31648.",),
        "keywords": ("dptech", "迪普"),
        "cpu_oids": ("1.3.6.1.4.1.31648.3.15.1.1.2",),
        "mem_oids": ("1.3.6.1.4.1.31648.3.15.1.1.3",),
        "temp_oids": ("1.3.6.1.4.1.31648.3.15.1.1.5",),
        "fan_status_oids": ("1.3.6.1.4.1.31648.3.15.1.1.6",),
        "fan_ok_values": (1,),
        "psu_status_oids": ("1.3.6.1.4.1.31648.3.15.1.1.7",),
        "psu_ok_values": (1,),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
    {
        "id": "inspur_sugon_bmc",
        "label": "浪潮 / 曙光服务器 BMC",
        "category": "bmc",
        "enterprise_prefixes": ("1.3.6.1.4.1.37945.", "1.3.6.1.4.1.16394."),
        "keywords": ("inspur", "sugon", "浪潮", "曙光"),
        "cpu_oids": (),
        "mem_oids": (),
        "temp_oids": ("1.3.6.1.4.1.37945.2.1.1.4",),
        "fan_status_oids": ("1.3.6.1.4.1.37945.2.1.2.4",),
        "fan_ok_values": (1, 0),
        "psu_status_oids": ("1.3.6.1.4.1.37945.2.1.3.4",),
        "psu_ok_values": (1, 0),
        "ddm_rx_oids": (),
        "ddm_tx_oids": (),
        "ddm_scale": 0.01,
    },
]

GENERIC_PROFILE: dict[str, Any] = {
    "id": "generic",
    "label": "通用 RFC 设备",
    "category": "other",
    "enterprise_prefixes": (),
    "keywords": (),
    "cpu_oids": (),
    "mem_oids": (),
    "temp_oids": (),
    "fan_status_oids": (),
    "fan_ok_values": (1,),
    "psu_status_oids": (),
    "psu_ok_values": (1,),
    "ddm_rx_oids": (),
    "ddm_tx_oids": (),
    "ddm_scale": 0.01,
}

# Process-wide registry populated at startup and whenever custom_oid_profiles.json is saved.
_CUSTOM_PROFILES: list[dict[str, Any]] = []


def _parse_str_tuple(raw: Any, *, ensure_dot_prefix: bool = False) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        items = [x.strip() for x in str(raw).replace("，", ",").replace("\n", ",").split(",")]
    cleaned: list[str] = []
    for item in items:
        val = item.lstrip(".")
        if not val:
            continue
        if ensure_dot_prefix and not val.endswith("."):
            val = val + "."
        if val not in cleaned:
            cleaned.append(val)
    return tuple(cleaned)


def _parse_int_tuple(raw: Any, default: tuple[int, ...] = (1,)) -> tuple[int, ...]:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, tuple)):
        parts = [str(x).strip() for x in raw]
    else:
        parts = [x.strip() for x in str(raw).replace("，", ",").split(",")]
    vals: list[int] = []
    for p in parts:
        if not p:
            continue
        try:
            vals.append(int(p))
        except ValueError:
            continue
    return tuple(vals) if vals else default


def normalize_oid_profile(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a custom or built-in OID profile dict."""
    label = str(raw.get("label") or raw.get("name") or "").strip()
    pid = str(raw.get("id") or "").strip() or f"custom_{abs(hash(label)) % 100000}"
    if not label:
        raise ValueError("模板名称不能为空。")
    prefixes = _parse_str_tuple(raw.get("enterprise_prefixes"), ensure_dot_prefix=True)
    keywords = tuple(k.lower() for k in _parse_str_tuple(raw.get("keywords")))
    if not prefixes and not keywords:
        raise ValueError("请至少填写一个企业 OID 前缀或 sysDescr 匹配关键字。")
    try:
        scale = float(raw.get("ddm_scale", 0.01) or 0.01)
        if scale <= 0:
            scale = 0.01
    except (TypeError, ValueError):
        scale = 0.01
    return {
        "id": pid,
        "label": label,
        "category": str(raw.get("category") or "custom"),
        "custom": True,
        "enterprise_prefixes": prefixes,
        "keywords": keywords,
        "cpu_oids": _parse_str_tuple(raw.get("cpu_oids")),
        "mem_oids": _parse_str_tuple(raw.get("mem_oids")),
        "temp_oids": _parse_str_tuple(raw.get("temp_oids")),
        "fan_status_oids": _parse_str_tuple(raw.get("fan_status_oids")),
        "fan_ok_values": _parse_int_tuple(raw.get("fan_ok_values"), default=(1,)),
        "psu_status_oids": _parse_str_tuple(raw.get("psu_status_oids")),
        "psu_ok_values": _parse_int_tuple(raw.get("psu_ok_values"), default=(1,)),
        "ddm_rx_oids": _parse_str_tuple(raw.get("ddm_rx_oids")),
        "ddm_tx_oids": _parse_str_tuple(raw.get("ddm_tx_oids")),
        "ddm_scale": scale,
    }


def serialize_oid_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Convert normalized tuple fields into JSON-friendly lists."""
    return {
        "id": str(profile.get("id", "")),
        "label": str(profile.get("label", "")),
        "category": str(profile.get("category", "custom")),
        "enterprise_prefixes": list(profile.get("enterprise_prefixes", ())),
        "keywords": list(profile.get("keywords", ())),
        "cpu_oids": list(profile.get("cpu_oids", ())),
        "mem_oids": list(profile.get("mem_oids", ())),
        "temp_oids": list(profile.get("temp_oids", ())),
        "fan_status_oids": list(profile.get("fan_status_oids", ())),
        "fan_ok_values": list(profile.get("fan_ok_values", (1,))),
        "psu_status_oids": list(profile.get("psu_status_oids", ())),
        "psu_ok_values": list(profile.get("psu_ok_values", (1,))),
        "ddm_rx_oids": list(profile.get("ddm_rx_oids", ())),
        "ddm_tx_oids": list(profile.get("ddm_tx_oids", ())),
        "ddm_scale": float(profile.get("ddm_scale", 0.01) or 0.01),
    }


def load_custom_profiles(path: Path) -> list[dict[str, Any]]:
    """Load and normalize custom OID profiles from config/custom_oid_profiles.json."""
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    profiles: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            validate_custom_profile_raw(item)  # the file may have been edited by hand
            profiles.append(normalize_oid_profile(item))
        except ValueError as error:
            _logger.warning("已忽略不合规的自定义 OID 模板 %r：%s", str(item.get("label") or item.get("id") or "")[:60], error)
    return profiles


def save_custom_profiles(path: Path, profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Atomically persist custom OID profiles and refresh the in-memory registry."""
    for profile in profiles:
        validate_custom_profile_raw(profile)
    normalized = [normalize_oid_profile(p) for p in profiles]
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [serialize_oid_profile(p) for p in normalized]
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".custom_oid.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    set_custom_profiles(normalized)
    return normalized


def set_custom_profiles(profiles: list[dict[str, Any]]) -> None:
    """Register custom OID profiles in memory so SNMP checks use them immediately."""
    global _CUSTOM_PROFILES
    _CUSTOM_PROFILES = [deepcopy(p) for p in profiles]


def get_custom_profiles() -> list[dict[str, Any]]:
    """Return a copy of currently registered custom OID profiles."""
    return [deepcopy(p) for p in _CUSTOM_PROFILES]


def _match_in_pool(oid_clean: str, descr_lower: str, pool: list[dict[str, Any]]) -> dict[str, Any] | None:
    # Longest enterprise OID prefix wins (e.g. 2011.2.235. before 2011.)
    best_profile: dict[str, Any] | None = None
    best_prefix_len = -1
    if oid_clean:
        for profile in pool:
            for prefix in profile.get("enterprise_prefixes", ()):
                bare = prefix.rstrip(".")
                if oid_clean.startswith(prefix) or oid_clean == bare:
                    if len(bare) > best_prefix_len:
                        best_prefix_len = len(bare)
                        best_profile = profile
    if best_profile is not None:
        return best_profile
    if descr_lower:
        for profile in pool:
            if any(kw in descr_lower for kw in profile.get("keywords", ())):
                return profile
    return None


def match_vendor_profile(
    sys_object_id: str = "",
    sys_descr: str = "",
    *,
    custom_profiles: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Identify the best matching SNMP vendor OID profile (custom profiles take precedence)."""
    oid_clean = str(sys_object_id or "").strip().lstrip(".")
    descr_lower = str(sys_descr or "").lower()

    active_custom = custom_profiles if custom_profiles is not None else _CUSTOM_PROFILES
    if active_custom:
        hit = _match_in_pool(oid_clean, descr_lower, active_custom)
        if hit is not None:
            return hit

    hit = _match_in_pool(oid_clean, descr_lower, VENDOR_PROFILES)
    return hit if hit is not None else GENERIC_PROFILE
