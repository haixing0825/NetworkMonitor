"""V4.4 phase 2: filling in passwords by rule, and the six small faults that phase 1 left. All data here is made up."""
import unittest
from unittest import mock

from app.session_host import clipboard, table_reader
from tests.test_v44_session_host_and_vault import MASTER, OTHER, HostCase

CSV = "名称,密码\nx,pw-file\n".encode()
DPAPI_MESSAGE = "Windows 本机快捷解锁加密失败，请检查当前 Windows 账户凭据服务。"


class MinorTests(HostCase):
    """What phase 1 left open."""

    def setUp(self) -> None:
        super().setUp()
        self.init()

    # ---- 1: an upload that is being read while the vault is locked
    def test_a_file_read_while_the_vault_was_locked_is_not_kept(self) -> None:
        for lock in (self.host.vault.lock, self.host.system_locked):
            self.ok("POST", "/vault/unlock", {"master_password": MASTER})
            real = table_reader.open_table

            def slow(raw: bytes, name: str, lock=lock, real=real):
                table = real(raw, name)
                lock()
                return table

            with mock.patch.object(table_reader, "open_table", slow):
                self.refused(423, "VAULT_LOCKED", "POST", "/imports", content=CSV, headers={"X-File-Name": "a.csv"})
            self.assertIsNone(self.host.imports._staged)

    def test_locked_and_opened_again_while_the_file_was_read_is_still_a_lock(self) -> None:
        real = table_reader.open_table

        def slow(raw: bytes, name: str):
            self.host.vault.lock()
            self.host.vault.unlock(MASTER)
            return real(raw, name)

        with mock.patch.object(table_reader, "open_table", slow):
            self.refused(423, "VAULT_LOCKED", "POST", "/imports", content=CSV, headers={"X-File-Name": "a.csv"})
        self.assertIsNone(self.host.imports._staged)
        self.ok("POST", "/imports", content=CSV, headers={"X-File-Name": "a.csv"})

    # ---- 2: a backup that is opened while the vault is locked
    def backup(self) -> bytes:
        self.put()
        return self.send("POST", "/vault/backup", {"backup_password": "backup-password", "master_password": MASTER}).content

    def inspect(self, raw: bytes, status: int = 200) -> dict:
        return self.ok("POST", "/vault/restore/inspect", status=status, content=raw, headers={"X-NM-Backup-Password": "backup-password"})

    def test_a_locked_vault_opens_no_backup(self) -> None:
        raw = self.backup()
        self.ok("POST", "/vault/lock", {})
        with mock.patch("app.session_host.backup_file.unpack") as unpack:
            self.assertEqual(self.inspect(raw, 423)["code"], "VAULT_LOCKED")
            unpack.assert_not_called()
        self.assertEqual(self.host._restores, {})

    def test_a_backup_opened_while_the_vault_was_locked_is_not_kept(self) -> None:
        raw = self.backup()
        real = self.host.vault.inspect

        def slow(content):
            self.host.vault.lock()
            return real(content)

        with mock.patch.object(self.host.vault, "inspect", slow):
            self.assertEqual(self.inspect(raw, 423)["code"], "VAULT_LOCKED")
        self.assertEqual(self.host._restores, {})

    # ---- 3: no program for the clipboard
    def test_without_a_program_for_the_clipboard_nothing_is_tried_again(self) -> None:
        with mock.patch.dict("os.environ", {"DISPLAY": "", "WAYLAND_DISPLAY": ""}), mock.patch.object(clipboard.threading, "Timer") as timer:
            for backend in (clipboard.LinuxClipboard(), clipboard.Backend()):
                guard = clipboard.ClipboardGuard(backend)
                with self.assertRaises(clipboard.ClipboardError):
                    guard.copy("pw-one")
                timer.assert_not_called()
                guard.clear()  # there is nothing of ours to clear
                self.assertEqual(guard._ours, [])

    def test_a_program_that_goes_away_ends_the_clearing_too(self) -> None:
        with mock.patch.object(clipboard.threading, "Timer") as timer:
            guard = clipboard.ClipboardGuard(self.board)
            guard.copy("pw-one")
            with mock.patch.object(self.board, "clear_if", side_effect=clipboard.ClipboardUnavailable("weg")):
                timer.call_args.args[1](*timer.call_args.kwargs["args"])
            self.assertEqual(timer.call_count, 1)

    # ---- 4: Windows refuses to keep the key
    def test_windows_refusing_to_keep_the_key_is_said_plainly(self) -> None:
        with mock.patch("app.session_host.dpapi.available", return_value=True):
            with mock.patch("app.session_host.dpapi.protect", side_effect=OSError(5, "CryptProtectData")):
                answer = self.refused(500, "DPAPI_FAILED", "PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": MASTER})
            self.assertEqual(answer["detail"]["message"], DPAPI_MESSAGE)
            self.assertFalse(self.ok("GET", "/vault/status")["dpapi_enabled"])
            with mock.patch("app.session_host.dpapi.protect", return_value=b"blob"):
                self.ok("PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": MASTER})
            self.ok("POST", "/vault/lock", {})
            with mock.patch("app.session_host.dpapi.unprotect", side_effect=OSError(5, "CryptUnprotectData")):
                self.assertEqual(self.refused(500, "DPAPI_FAILED", "POST", "/vault/unlock", {})["detail"]["message"], DPAPI_MESSAGE)
        self.assertEqual(self.ok("GET", "/vault/status")["state"], "locked")

    # ---- 5: what a killed copy left behind
    def test_unfinished_copies_are_removed(self) -> None:
        folder = self.data / "ledger-backups"

        def leave(name: str) -> None:
            (folder / name).mkdir(parents=True)
            (folder / name / "vault.db").write_bytes(b"x")

        leave(".vault-tmp-0123456789ab")
        leave(".ledger-tmp-1")  # the ledger's own
        leave("vault-20260101-000000-000000-before-restore")
        self.host.close()
        self.boot()
        kept = {".ledger-tmp-1", "vault-20260101-000000-000000-before-restore"}
        self.assertEqual({path.name for path in folder.iterdir()}, kept)
        leave(".vault-tmp-ffffffffffff")
        self.host.close()
        self.assertEqual({path.name for path in folder.iterdir()}, kept)

    # ---- 6: one count for all that asks for the master password while the vault is open
    def test_all_doors_of_an_open_vault_share_one_count(self) -> None:
        self.put()
        wrong = "wrong password"
        doors = (("POST", "/vault/master-password", {"current_password": wrong, "new_password": OTHER}),
                 ("POST", "/vault/sets/s1/slots/A/reveal", {"master_password": wrong}),
                 ("POST", "/vault/backup", {"backup_password": "backup-password", "master_password": wrong}),
                 ("PATCH", "/vault/settings", {"dpapi_enabled": True, "master_password": wrong}))
        with mock.patch("app.session_host.dpapi.available", return_value=True):
            for door in (*doors, doors[0]):
                self.refused(403, "WRONG_PASSWORD", *door)
            for door in doors:
                self.refused(429, "RETRY_LATER", *door)
            right = {"current_password": MASTER, "new_password": OTHER}
            self.refused(429, "RETRY_LATER", "POST", "/vault/master-password", right)
            self.clock.now += 30
            self.ok("POST", "/vault/master-password", right)

    def test_a_locked_vault_has_one_count_too(self) -> None:
        self.ok("POST", "/vault/lock", {})
        for _ in range(3):
            self.refused(403, "WRONG_PASSWORD", "POST", "/vault/unlock", {"master_password": "wrong password"})
        for _ in range(2):
            self.refused(403, "WRONG_PASSWORD", "POST", "/vault/master-password", {"current_password": "wrong password", "new_password": OTHER})
        self.refused(429, "RETRY_LATER", "POST", "/vault/unlock", {"master_password": MASTER})


if __name__ == "__main__":
    unittest.main()
