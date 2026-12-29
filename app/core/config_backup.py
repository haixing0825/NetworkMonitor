"""Strictly read-only SSH switch configuration backup, change-only archiving, and visual Diff."""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.ssh_credentials import decrypt_credential_for_session
from app.utils.redaction import redact_text, safe_address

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
    try:
        target_path.write_text(normalized, encoding="utf-8")
    except OSError:  # a full disk leaves a part of it, which must not pass for a backup
        target_path.unlink(missing_ok=True)
        raise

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


KNOWN_HOSTS_FILENAME = "ssh_known_hosts"
_KNOWN_HOSTS_LOCK = threading.Lock()


def known_hosts_path(config_dir: Path) -> Path:
    """Location of the app's own SSH known_hosts file (next to the credentials)."""
    return Path(config_dir) / KNOWN_HOSTS_FILENAME


def host_key_entry_name(address: str, port: int = 22) -> str:
    """Return the known_hosts host field paramiko uses for this address and port."""
    host = str(address).strip()
    return host if int(port) == 22 else f"[{host}]:{int(port)}"


def host_key_fingerprint(key: Any) -> str:
    """OpenSSH-style SHA256 fingerprint, e.g. 'SHA256:abc...' (no padding)."""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _load_host_keys(path: Path) -> Any:
    """Parse the trust file strictly; any unreadable line raises RuntimeError.

    paramiko's own ``HostKeys.load`` silently skips lines it cannot parse
    (missing fields, unknown key type), which would drop that device's pin
    and quietly re-trust whatever key it presents next. A damaged trust file
    must instead make backups refuse to connect until it is repaired.
    """
    import paramiko
    from paramiko.hostkeys import HostKeyEntry

    keys = paramiko.HostKeys()
    if not path.exists():
        return keys
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise RuntimeError(f"无法读取 SSH 主机密钥信任文件 {path}：{error}") from error
    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            entry = HostKeyEntry.from_line(stripped, lineno)
        except Exception as error:  # InvalidHostKey, SSHException, ...
            entry = None
            detail = str(error)
        else:
            detail = "无法识别的格式或密钥类型"
        if entry is None or entry.key is None:
            raise RuntimeError(
                f"SSH 主机密钥信任文件 {path} 第 {lineno} 行已损坏（{detail}），"
                "为安全起见已拒绝连接。请修复或删除该行后重试（删除后对应设备会重新首次信任）。"
            )
        for host_name in entry.hostnames:
            keys.add(host_name, entry.key.get_name(), entry.key)
    return keys


def _save_host_keys_atomic(keys: Any, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".known_hosts.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    try:
        keys.save(tmp_name)
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _remember_host_key(path: Path, hostname: str, key: Any) -> None:
    """Persist a first-seen host key; re-read under a lock so parallel workers merge.

    The caller decided the host was unknown from a snapshot taken before
    connecting. If another worker trusted a key for this host meanwhile, a
    different key here is a changed key, not a new one: refuse it.
    """
    import paramiko

    with _KNOWN_HOSTS_LOCK:
        keys = _load_host_keys(path)
        existing = keys.lookup(hostname)
        if existing:
            same_type = existing.get(key.get_name())
            if same_type == key:
                return
            raise paramiko.BadHostKeyException(hostname, key, same_type or next(iter(existing.values())))
        keys.add(hostname, key.get_name(), key)
        _save_host_keys_atomic(keys, path)


def forget_host_key(config_dir: Path, address: str, port: int = 22) -> bool:
    """Drop the trusted key for one device so the next backup re-learns it.

    Used after a switch is legitimately replaced or its SSH keys regenerated.
    Returns True if an entry was removed.
    """
    path = known_hosts_path(config_dir)
    name = host_key_entry_name(address, port)
    with _KNOWN_HOSTS_LOCK:
        if not path.exists():
            return False
        keys = _load_host_keys(path)
        if name not in keys:
            return False
        # HostKeys.__delitem__ drops only the first matching entry; a host can
        # have one line per key type.
        while name in keys:
            del keys[name]
        _save_host_keys_atomic(keys, path)
        return True


def _trust_on_first_use_policy(path: Path, learned: list[str]) -> Any:
    """Build a paramiko policy that records unknown host keys (TOFU).

    Paramiko only consults the policy for hosts absent from the client's host
    keys; a *changed* key for a known host raises BadHostKeyException before
    any authentication, so the password is never sent to an impostor.
    """
    import paramiko

    class _TrustOnFirstUse(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
            _remember_host_key(path, hostname, key)  # raises if another worker pinned a different key
            client.get_host_keys().add(hostname, key.get_name(), key)
            fingerprint = host_key_fingerprint(key)
            learned.append(fingerprint)
            _logger.warning("首次连接 %s，已记录其 SSH 主机密钥（%s %s），请与设备上的指纹核对", hostname, key.get_name(), fingerprint)

    return _TrustOnFirstUse()


def _enable_legacy_ssh_algorithms() -> None:
    """Allow legacy switch KEX/cipher/hostkey algorithms in paramiko when needed."""
    try:
        import paramiko

        transport = paramiko.Transport
        for attr, info_attr, legacy_items in (
            ("_preferred_kex", "_kex_info", ("diffie-hellman-group14-sha1", "diffie-hellman-group-exchange-sha1", "diffie-hellman-group1-sha1")),
            ("_preferred_keys", "_key_info", ("ssh-rsa",)),
            ("_preferred_ciphers", "_cipher_info", ("aes128-cbc", "aes256-cbc", "3des-cbc")),
        ):
            current = getattr(transport, attr, None)
            supported = getattr(transport, info_attr, {})
            if isinstance(current, tuple):
                # Only advertise algorithms this paramiko still implements:
                # newer releases dropped the SHA1 KEX / ssh-rsa entries, and
                # negotiating an advertised-but-unimplemented one raises
                # KeyError mid-handshake (and breaks server-mode transports).
                usable = [item for item in legacy_items if item in supported]
                merged = tuple(dict.fromkeys([*current, *usable]))
                setattr(transport, attr, merged)
    except Exception:
        pass


def _with_learned_key(result: dict[str, Any], learned: list[str]) -> dict[str, Any]:
    if learned:
        result["new_host_key"] = learned[-1]
    return result


def fetch_switch_config_ssh(
    address: str,
    username: str,
    password: str,
    *,
    port: int = 22,
    vendor: str = "huawei",
    timeout: float = 15.0,
    known_hosts: Path,
) -> dict[str, Any]:
    """Connect over SSH using paramiko and execute strictly read-only running-config pull.

    The server's host key is verified against ``known_hosts`` (trust on first
    use): an unknown device is recorded, a changed key is refused before the
    password is sent.
    """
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
    learned: list[str] = []
    try:
        with _KNOWN_HOSTS_LOCK:
            trusted = _load_host_keys(known_hosts)
        for host_name, by_type in trusted.items():
            for key_type, key in by_type.items():
                client.get_host_keys().add(host_name, key_type, key)
    except RuntimeError as error:
        return {"ok": False, "error": str(error)}
    client.set_missing_host_key_policy(_trust_on_first_use_policy(known_hosts, learned))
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
            return _with_learned_key({"ok": False, "error": "设备返回配置为空，请检查账号权限或厂商命令模板。"}, learned)
        return _with_learned_key({"ok": True, "config_text": output, "vendor": vendor}, learned)
    except paramiko.BadHostKeyException as error:
        # Raised during key exchange, before authentication: no password sent.
        _logger.error(
            "%s:%s 的 SSH 主机密钥与已信任的不一致（已信任 %s，本次 %s），已拒绝连接",
            address, port, host_key_fingerprint(error.expected_key), host_key_fingerprint(error.key),
        )
        return {
            "ok": False,
            "host_key_changed": True,
            "error": (
                "SSH 主机密钥与首次连接时记录的不一致，已拒绝连接且未发送密码。"
                "可能遭到中间人攻击，也可能是设备已更换或重新生成了密钥。"
                f"已信任指纹 {host_key_fingerprint(error.expected_key)}，本次指纹 {host_key_fingerprint(error.key)}。"
                "确认设备变更属实后，请在配置备份窗口选中该设备并点击「重置主机密钥信任」。"
            ),
        }
    except Exception as error:
        msg = str(error)
        if password:
            msg = msg.replace(password, "<密码已隐藏>")
        # The key may have been pinned before auth or the shell failed; the
        # operator still needs to verify that fingerprint.
        return _with_learned_key({"ok": False, "error": msg}, learned)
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
        if cred.get("decrypt_failed"):
            return {
                "name": name, "address": addr, "ok": False, "changed": False,
                "error": (
                    f"SSH 凭据模板「{cred.get('name', '')}」的密码无法解密（可能更换了电脑、系统用户，"
                    "或 config/.cred_salt 被替换），未发起连接。请在「只读 SSH 凭据模板」中重新输入密码并保存。"
                ),
            }
        vendor = infer_backup_vendor(str(target.get("ssh_vendor") or cred.get("vendor") or "auto"))
        res = fetch_switch_config_ssh(
            addr,
            cred["username"],
            cred["password"],
            port=cred["port"],
            vendor=vendor,
            timeout=timeout,
            known_hosts=known_hosts_path(config_dir),
        )
        if not res.get("ok"):
            return {
                "name": name, "address": addr, "ok": False, "changed": False,
                "error": res.get("error", "备份失败"), "host_key_changed": bool(res.get("host_key_changed")),
                "new_host_key": res.get("new_host_key", ""),
            }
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
            "new_host_key": res.get("new_host_key", ""),
        }

    with ThreadPoolExecutor(max_workers=min(max_workers, len(eligible)), thread_name_prefix="cfg-backup") as pool:
        return list(pool.map(_worker, eligible))


def summarize_backup_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Split batch results into counts, newly pinned keys, and host-key alerts.

    Scheduled backups run unattended, so a refused key change (possible
    man-in-the-middle) must be raised as an alert, and keys pinned on first
    use must be logged for the operator to verify.
    """
    ok = [r for r in results if r.get("ok")]
    changed_keys = [r for r in results if r.get("host_key_changed")]
    learned = [r for r in results if r.get("new_host_key")]
    alert = ""
    if changed_keys:
        lines = "\n".join(f"> {redact_text(r.get('name', ''), r.get('address'))} ({safe_address(r.get('address'))})" for r in changed_keys[:20])
        alert = (
            "### <font color=\"warning\">交换机 SSH 主机密钥校验失败</font>\n"
            f"> 以下 {len(changed_keys)} 台设备的 SSH 主机密钥与已信任的不一致，定时配置备份已拒绝连接（未发送密码）。\n"
            "> 可能遭到中间人攻击，也可能是设备已更换或重新生成了密钥，请人工核实。\n"
            f"{lines}"
        )
    return {
        "total": len(results),
        "ok": len(ok),
        "changed": sum(1 for r in ok if r.get("changed")),
        "host_key_changed": changed_keys,
        "new_host_keys": learned,
        "alert_markdown": alert,
    }
