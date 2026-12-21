"""TCP socket connectivity check."""
from __future__ import annotations

import errno
import socket
import time

from app.core.result_kinds import DNS_FAIL, INTERNAL, OK, PERMISSION, REFUSED, TIMEOUT, make_result


def _parse_address(address: str) -> tuple[str, int]:
    """Parse host:port, including bracketed IPv6 addresses."""
    if address.startswith("["):
        host, separator, port = address[1:].partition("]:")
        if not separator:
            raise ValueError("TCP 地址格式应为 [IPv6]:端口")
    else:
        host, separator, port = address.rpartition(":")
        if not separator:
            raise ValueError("TCP 地址格式应为 主机:端口，例如 192.168.1.1:443")
    return host.strip(), int(port)


def check(address: str) -> dict[str, object]:
    """Attempt a TCP connection with a three-second timeout."""
    try:
        host, port = _parse_address(address)
        start = time.perf_counter()
        with socket.create_connection((host, port), timeout=3):
            latency = round((time.perf_counter() - start) * 1000, 2)
        return make_result(OK, latency=latency)
    except socket.gaierror as error:
        return make_result(DNS_FAIL, error_msg=str(error))
    except ConnectionRefusedError as error:
        return make_result(REFUSED, error_msg=str(error))
    except TimeoutError as error:  # socket.timeout is an alias of TimeoutError
        return make_result(TIMEOUT, error_msg=str(error))
    except PermissionError as error:
        # EPERM: local netfilter blocks us. EACCES is how an ICMPv6 admin-prohibited
        # reject from the target's firewall surfaces, which is a target-side refusal.
        if error.errno == errno.EACCES:
            return make_result(REFUSED, error_msg=str(error))
        return make_result(PERMISSION, error_msg=str(error))
    except OSError as error:
        return make_result(REFUSED, error_msg=str(error))
    except ValueError as error:
        return make_result(INTERNAL, error_msg=str(error))
