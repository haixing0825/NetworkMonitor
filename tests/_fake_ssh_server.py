"""An SSH server on 127.0.0.1 for the tests of the terminal. It is no device, and its accounts are made up."""
from __future__ import annotations

import socket
import threading
import time

import paramiko


class _Login(paramiko.ServerInterface):
    def __init__(self, owner: FakeSshServer) -> None:
        self.owner = owner

    def get_allowed_auths(self, username: str) -> str:
        return ",".join(self.owner.methods)

    def check_auth_password(self, username: str, password: str) -> int:
        self.owner.attempts.append((username, password))
        return paramiko.AUTH_SUCCESSFUL if "password" in self.owner.methods and self.owner.users.get(username) == password else paramiko.AUTH_FAILED

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        self.owner.attempts.append((username, "key:" + key.get_base64()))
        return paramiko.AUTH_SUCCESSFUL if key.get_base64() == self.owner.public_key else paramiko.AUTH_FAILED

    def check_auth_interactive(self, username: str, submethods: str) -> paramiko.InteractiveQuery:
        return paramiko.InteractiveQuery("", "", ("Password: ", False))

    def check_auth_interactive_response(self, responses: list[str]) -> int:
        self.owner.attempts.append(("interactive", *responses))
        return paramiko.AUTH_SUCCESSFUL if list(responses) == list(self.owner.users.values())[:1] else paramiko.AUTH_FAILED

    def check_channel_request(self, kind: str, chanid: int) -> int:
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, channel, term, width, height, pixelwidth, pixelheight, modes) -> bool:
        self.owner.sizes.append((width, height))
        return True

    def check_channel_shell_request(self, channel) -> bool:
        threading.Thread(target=self.owner.shell, args=(channel,), daemon=True).start()
        return True

    def check_channel_window_change_request(self, channel, width, height, pixelwidth, pixelheight) -> bool:
        self.owner.sizes.append((width, height))
        return True


class FakeSshServer:
    """``attempts``: each login that was tried, with its password. ``sizes``: of the terminal, one after the other."""

    def __init__(self, users: dict[str, str] | None = None, methods: tuple[str, ...] = ("password",)) -> None:
        self.users, self.methods, self.public_key = users or {"admin": "pw-one"}, methods, ""
        self.key = paramiko.ECDSAKey.generate()
        self.attempts: list[tuple] = []
        self.sizes: list[tuple[int, int]] = []
        self.typed = b""
        self.transports: list[paramiko.Transport] = []
        self.mute = False  # accepts connections and says nothing
        self.connections = 0
        self._sockets: list[socket.socket] = []
        self._listening = socket.create_server(("127.0.0.1", 0))
        self.port = int(self._listening.getsockname()[1])
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listening.accept()
            except OSError:
                return
            self.connections += 1
            self._sockets.append(client)
            if self.mute:
                continue
            transport = paramiko.Transport(client)
            transport.set_log_channel("test.fake-ssh")
            transport.add_server_key(self.key)
            self.transports.append(transport)
            try:
                transport.start_server(event=threading.Event(), server=_Login(self))
            except (paramiko.SSHException, EOFError, OSError):
                pass

    def shell(self, channel: paramiko.Channel) -> None:
        """Repeats what it gets; "exit" ends it, "flood" sends a megabyte."""
        try:
            channel.sendall(b"welcome\r\n")
            while data := channel.recv(65536):
                self.typed += data
                if b"exit" in data:
                    channel.send_exit_status(0)
                    break
                channel.sendall(b"x" * 1024 * 1024 + b"END" if b"flood" in data else data)
        except (OSError, EOFError, paramiko.SSHException):
            pass
        channel.close()

    def alive(self) -> int:
        return sum(transport.is_active() for transport in self.transports)

    def until_gone(self, seconds: float = 5.0) -> bool:
        end = time.monotonic() + seconds
        while self.alive() and time.monotonic() < end:
            time.sleep(0.02)
        return not self.alive()

    def close(self) -> None:
        # An accept() that waits is not ended by close() alone.
        try:
            self._listening.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._listening.close()
        for transport in self.transports:
            transport.close()
        for client in self._sockets:
            client.close()
