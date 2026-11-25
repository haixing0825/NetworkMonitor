"""Vendor SNMP OID profiles for mainstream switches and network appliances."""
from __future__ import annotations

from typing import Any

# Built-in vendor profiles keyed by enterprise OID prefix under 1.3.6.1.4.1.
# Each metric OID list is tried in order until a valid numeric reading is returned.
VENDOR_PROFILES: list[dict[str, Any]] = [
    {
        "id": "huawei",
        "label": "华为 (Huawei VRP)",
        "enterprise_prefixes": ("1.3.6.1.4.1.2011.",),
        "keywords": ("huawei", "vrp", "versatile routing platform"),
        "cpu_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.1.1.5",),
        "mem_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.1.1.7",),
        "temp_oids": ("1.3.6.1.4.1.2011.5.25.31.1.1.1.1.11",),
    },
    {
        "id": "h3c",
        "label": "华三 (H3C Comware)",
        "enterprise_prefixes": ("1.3.6.1.4.1.25506.", "1.3.6.1.4.1.2011.10."),
        "keywords": ("h3c", "comware"),
        "cpu_oids": ("1.3.6.1.4.1.25506.2.6.1.1.1.1.6",),
        "mem_oids": ("1.3.6.1.4.1.25506.2.6.1.1.1.1.8",),
        "temp_oids": ("1.3.6.1.4.1.25506.2.6.1.1.1.1.12",),
    },
    {
        "id": "cisco",
        "label": "思科 (Cisco IOS/NX-OS)",
        "enterprise_prefixes": ("1.3.6.1.4.1.9.",),
        "keywords": ("cisco", "nx-os", "ios software"),
        "cpu_oids": (
            "1.3.6.1.4.1.9.9.109.1.1.1.1.8",
            "1.3.6.1.4.1.9.9.109.1.1.1.1.5",
        ),
        "mem_oids": (),
        "temp_oids": ("1.3.6.1.4.1.9.9.13.1.3.1.3",),
    },
    {
        "id": "ruijie",
        "label": "锐捷 (Ruijie RGOS)",
        "enterprise_prefixes": ("1.3.6.1.4.1.4881.",),
        "keywords": ("ruijie", "rgos"),
        "cpu_oids": ("1.3.6.1.4.1.4881.1.1.10.2.36.1.1.2",),
        "mem_oids": ("1.3.6.1.4.1.4881.1.1.10.2.35.1.1.1.3",),
        "temp_oids": ("1.3.6.1.4.1.4881.1.1.10.2.1.1.23.1.3",),
    },
]

GENERIC_PROFILE: dict[str, Any] = {
    "id": "generic",
    "label": "通用 RFC 设备",
    "enterprise_prefixes": (),
    "keywords": (),
    "cpu_oids": (),
    "mem_oids": (),
    "temp_oids": (),
}


def match_vendor_profile(sys_object_id: str = "", sys_descr: str = "") -> dict[str, Any]:
    """Identify the best matching SNMP vendor OID profile from sysObjectID or sysDescr."""
    oid_clean = str(sys_object_id or "").strip().lstrip(".")
    for profile in VENDOR_PROFILES:
        for prefix in profile["enterprise_prefixes"]:
            if oid_clean.startswith(prefix) or oid_clean == prefix.rstrip("."):
                return profile
    descr_lower = str(sys_descr or "").lower()
    if descr_lower:
        for profile in VENDOR_PROFILES:
            if any(kw in descr_lower for kw in profile["keywords"]):
                return profile
    return GENERIC_PROFILE
