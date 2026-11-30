"""Strictly read-only SSH switch configuration backup, change-only archiving, and visual Diff."""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.ssh_credentials import decrypt_credential_for_session

_logger = logging.getLogger("network_monitor")

# Strictly read-only vendor command templates: (disable_paging_cmd, fetch_config_cmd)
VENDOR_BACKUP_COMMANDS: dict[str, dict[str, Any]] = {
    "huawei": {
        "label": "华为 VRP",
        "paging": "screen-length 0 temporary",
        "command": "display current-configuration",
    },
    "h3c": {
        "label": "华三 Comware",
        "paging": "screen-length disable",
        "command": "display current-configuration",
    },
    "cisco": {
        "label": "思科 IOS / NX-OS",
        "paging": "terminal length 0",
        "command": "show running-config",
    },
    "ruijie": {
        "label": "锐捷 RGOS",
        "paging": "terminal length 0",
        "command": "show running-config",
    },
    "zte": {
        "label": "中兴 ZXR10",
        "paging": "terminal length 0",
        "command": "show running-config",
    },
    "maipu": {
        "label": "迈普 MyPower",
        "paging": "more off",
        "command": "show running-config",
    },
    "hillstone": {
        "label": "山石网科 StoneOS",
        "paging": "terminal length 0",
        "command": "show configuration",
    },
}

_FORBIDDEN_WRITE_TOKENS = (
    "configure", "conf t", "system-view", "sys ", "write", "save",
    "reboot", "reload", "delete", "erase", "format", "reset ", "undo ",
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_MORE_PROMPT_RE = re.compile(r"(?:----\s*More\s*----|--More--)", re.IGNORECASE)
_VOLATILE_LINE_RE = re.compile(
    r"^(?:#\s*!Software Version|!\s*Last configuration change|!\s*NVRAM config last updated|"
    r"Current configuration\s*:|Building configuration\.\.\.|return\s*$|#\s*Time:)",
    re.IGNORECASE,
)


def validate_readonly_command(command: str) -> None:
    """Refuse any command that could mutate, save, or reboot a network device."""
    low = f" {str(command or '').strip().lower()} "
    for forbidden in _FORBIDDEN_WRITE_TOKENS:
        if forbidden in low:
            raise ValueError(f"安全拦截：禁止执行非只读命令（检测到关键字 {forbidden.strip()!r}）。")


def infer_backup_vendor(vendor_hint: str = "", sys_descr: str = "") -> str:
    """Resolve vendor command template key from credential hint or SNMP sysDescr."""
    hint = str(vendor_hint or "").strip().lower()
    if hint in VENDOR_BACKUP_COMMANDS:
        return hint
    hay = str(sys_descr or "").lower()
    for key, keywords in (
        ("h3c", ("h3c", "comware")),
        ("huawei", ("huawei", "vrp")),
        ("ruijie", ("ruijie", "rgos")),
        ("zte", ("zte", "zxr10")),
        ("maipu", ("maipu", "mypower")),
        ("hillstone", ("hillstone", "stoneos")),
        ("cisco", ("cisco", "ios", "nx-os")),
    ):
        if any(k in hay for k in keywords):
            return key
    return "huawei"


def normalize_running_config(raw_text: str) -> str:
    """Strip ANSI control codes, pagination artifacts, and volatile timestamp lines for stable hashing."""
    text = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _ANSI_ESCAPE_RE.sub("", text)
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        had_more = bool(_MORE_PROMPT_RE.search(raw_line))
        stripped = _MORE_PROMPT_RE.sub("", raw_line).rstrip()
        if had_more and not stripped.strip():
            continue
        if _VOLATILE_LINE_RE.match(stripped.strip()):
            continue
        cleaned_lines.append(stripped)
    return "\n".join(cleaned_lines).strip() + "\n"


def _safe_device_dir_name(device_name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(device_name or "device").strip())
    return cleaned.strip(". ") or "device"


def _write_index(device_dir: Path, history: list[dict[str, Any]]) -> None:
    """Atomically replace index.json so a crash never leaves a truncated history."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=device_dir, prefix=".index.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(history, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, device_dir / "index.json")
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _read_index(device_dir: Path) -> list[dict[str, Any]]:
    idx_path = device_dir / "index.json"
    if not idx_path.exists():
        return []
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_config_snapshot(
    backup_root: Path,
    device_name: str,
    raw_config: str,
    *,
    address: str = "",
    vendor: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Archive a running config only if its normalized content changed since the latest snapshot."""
    normalized = normalize_running_config(raw_config)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    device_dir = backup_root / _safe_device_dir_name(device_name)
    device_dir.mkdir(parents=True, exist_ok=True)
    history = _read_index(device_dir)

    if history and history[-1].get("sha256") == digest:
        latest = history[-1]
        return {
            "changed": False,
            "filename": latest["filename"],
            "path": str(device_dir / latest["filename"]),
            "sha256": digest,
            "timestamp": latest["timestamp"],
            "lines": latest.get("lines", len(normalized.splitlines())),
            "snapshot_count": len(history),
        }

    ts = now or datetime.now()
    filename = f"{ts.strftime('%Y%m%d-%H%M%S')}.cfg"
    target_path = device_dir / filename
    # Avoid collision if two distinct backups occur within the same second.
    suffix = 1
    while target_path.exists():
        filename = f"{ts.strftime('%Y%m%d-%H%M%S')}_{suffix}.cfg"
        target_path = device_dir / filename
        suffix += 1
    target_path.write_text(normalized, encoding="utf-8")

    changed_lines = 0
    if history:
        prev_path = device_dir / str(history[-1]["filename"])
        if prev_path.exists():
            prev_text = prev_path.read_text(encoding="utf-8", errors="ignore")
            diff_items = diff_config_snapshots(prev_text, normalized)
            changed_lines = sum(1 for item in diff_items if item["tag"] in ("add", "del"))

    record = {
        "timestamp": ts.isoformat(timespec="seconds"),
        "filename": filename,
        "sha256": digest,
        "address": address,
        "vendor": vendor,
        "size": target_path.stat().st_size,
        "lines": len(normalized.splitlines()),
        "changed_lines": changed_lines,
    }
    history.append(record)
    _write_index(device_dir, history)
    return {
        "changed": True,
        "filename": filename,
        "path": str(target_path),
        "sha256": digest,
        "timestamp": record["timestamp"],
        "lines": record["lines"],
        "changed_lines": changed_lines,
        "snapshot_count": len(history),
    }


def list_device_snapshots(backup_root: Path, device_name: str) -> list[dict[str, Any]]:
    """Return archived snapshots for one device (newest first)."""
    device_dir = backup_root / _safe_device_dir_name(device_name)
    entries = _read_index(device_dir)
    valid = [e for e in entries if (device_dir / str(e.get("filename", ""))).exists()]
    valid.reverse()
    return valid


def read_snapshot_text(backup_root: Path, device_name: str, filename: str) -> str:
    # Only a bare file name inside the device folder is accepted; index.json
    # is user-editable and must not be able to point at other files.
    safe_name = Path(str(filename or "")).name
    if not safe_name or safe_name != str(filename):
        return ""
    path = backup_root / _safe_device_dir_name(device_name) / safe_name
    return path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""


def diff_config_snapshots(
    old_text: str,
    new_text: str,
    *,
    old_label: str = "旧版本",
    new_label: str = "新版本",
) -> list[dict[str, str]]:
    """Compute a unified diff with line classification tags for visual rendering."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    raw_diff = list(
        difflib.unified_diff(old_lines, new_lines, fromfile=old_label, tofile=new_label, lineterm="", n=3)
    )
    items: list[dict[str, str]] = []
    for line in raw_diff:
        if line.startswith("---") or line.startswith("+++"):
            tag = "header"
        elif line.startswith("@@"):
            tag = "hunk"
        elif line.startswith("+"):
            tag = "add"
        elif line.startswith("-"):
            tag = "del"
        else:
            tag = "ctx"
        items.append({"tag": tag, "text": line})
    return items


def _enable_legacy_ssh_algorithms() -> None:
    """Allow legacy switch KEX/cipher/hostkey algorithms in paramiko when needed."""
    try:
        import paramiko

        transport = paramiko.Transport
        for attr, legacy_items in (
            ("_preferred_kex", ("diffie-hellman-group14-sha1", "diffie-hellman-group-exchange-sha1", "diffie-hellman-group1-sha1")),
            ("_preferred_keys", ("ssh-rsa",)),
            ("_preferred_ciphers", ("aes128-cbc", "aes256-cbc", "3des-cbc")),
        ):
            current = getattr(transport, attr, None)
            if isinstance(current, tuple):
                merged = tuple(dict.fromkeys([*current, *legacy_items]))
                setattr(transport, attr, merged)
    except Exception:
        pass


def fetch_switch_config_ssh(
    address: str,
    username: str,
    password: str,
    *,
    port: int = 22,
    vendor: str = "huawei",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Connect over SSH using paramiko and execute strictly read-only running-config pull."""
    spec = VENDOR_BACKUP_COMMANDS.get(vendor, VENDOR_BACKUP_COMMANDS["huawei"])
    paging_cmd = str(spec["paging"])
    fetch_cmd = str(spec["command"])
    validate_readonly_command(paging_cmd)
    validate_readonly_command(fetch_cmd)

    try:
        import paramiko
    except ImportError:
        return {"ok": False, "error": "未安装 paramiko 库，请先执行 pip install paramiko。"}

    _enable_legacy_ssh_algorithms()
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=address,
            port=int(port),
            username=username,
            password=password,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
            allow_agent=False,
            look_for_keys=False,
        )
        shell = client.invoke_shell(width=200, height=50)
        shell.settimeout(timeout)

        def _drain(idle_wait: float = 1.2, max_wait: float = 18.0) -> str:
            chunks: list[str] = []
            deadline = time.monotonic() + max_wait
            last_recv = time.monotonic()
            while time.monotonic() < deadline:
                if shell.recv_ready():
                    data = shell.recv(65535).decode("utf-8", errors="replace")
                    chunks.append(data)
                    last_recv = time.monotonic()
                elif time.monotonic() - last_recv >= idle_wait and chunks:
                    break
                else:
                    time.sleep(0.15)
            return "".join(chunks)

        _drain(idle_wait=0.8, max_wait=4.0)
        shell.send(paging_cmd + "\n")
        _drain(idle_wait=0.6, max_wait=3.0)
        shell.send(fetch_cmd + "\n")
        output = _drain(idle_wait=2.0, max_wait=max(15.0, timeout))
        shell.close()
        if not output.strip():
            return {"ok": False, "error": "设备返回配置为空，请检查账号权限或厂商命令模板。"}
        return {"ok": True, "config_text": output, "vendor": vendor}
    except Exception as error:
        msg = str(error)
        if password:
            msg = msg.replace(password, "<密码已隐藏>")
        return {"ok": False, "error": msg}
    finally:
        try:
            client.close()
        except Exception:
            pass


def backup_targets_batch(
    targets: list[dict[str, Any]],
    credentials_by_id: dict[str, dict[str, Any]],
    config_dir: Path,
    backup_root: Path,
    *,
    timeout: float = 15.0,
    max_workers: int = 4,
) -> list[dict[str, Any]]:
    """Concurrently pull and archive configs for all targets bound to an SSH credential template."""
    eligible = [
        t for t in targets
        if str(t.get("ssh_credential_id") or "").strip() in credentials_by_id
        and str(t.get("address") or "").strip()
    ]
    if not eligible:
        return []

    def _worker(target: dict[str, Any]) -> dict[str, Any]:
        name = str(target.get("name") or "")
        addr = str(target.get("address") or "").strip()
        try:
            return _backup_one(target, name, addr)
        except Exception as error:
            # One device's disk/decrypt/parse failure must not abort the
            # whole batch (pool.map re-raises) or leave the dialog waiting.
            _logger.exception("交换机配置备份失败：%s (%s)", name, addr)
            return {"name": name, "address": addr, "ok": False, "changed": False, "error": f"备份异常：{error}"}

    def _backup_one(target: dict[str, Any], name: str, addr: str) -> dict[str, Any]:
        cred_id = str(target.get("ssh_credential_id") or "").strip()
        cred = decrypt_credential_for_session(credentials_by_id[cred_id], config_dir)
        vendor = infer_backup_vendor(str(target.get("ssh_vendor") or cred.get("vendor") or "auto"))
        res = fetch_switch_config_ssh(
            addr,
            cred["username"],
            cred["password"],
            port=cred["port"],
            vendor=vendor,
            timeout=timeout,
        )
        if not res.get("ok"):
            return {"name": name, "address": addr, "ok": False, "changed": False, "error": res.get("error", "备份失败")}
        saved = save_config_snapshot(
            backup_root,
            name,
            str(res["config_text"]),
            address=addr,
            vendor=vendor,
        )
        return {
            "name": name,
            "address": addr,
            "ok": True,
            "changed": bool(saved["changed"]),
            "filename": saved["filename"],
            "lines": saved["lines"],
            "changed_lines": saved.get("changed_lines", 0),
        }

    with ThreadPoolExecutor(max_workers=min(max_workers, len(eligible)), thread_name_prefix="cfg-backup") as pool:
        return list(pool.map(_worker, eligible))
