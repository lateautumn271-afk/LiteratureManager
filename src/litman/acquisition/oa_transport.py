"""Single-request OpenAlex metadata transport with a cancellable Windows worker."""
import asyncio
import base64
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import subprocess
import sys
import time

try:  # Windows-only, but the module must import everywhere
    import winreg  # type: ignore
except ImportError:  # pragma: no cover - non-Windows
    winreg = None  # type: ignore

WINDOWS = sys.platform == "win32"


def _require_windows(where):
    if not WINDOWS or winreg is None:
        raise RuntimeError("E_PLATFORM_UNSUPPORTED: %s requires Windows" % where)

from .oa_discovery import MAX_BODY, ORIGIN, SELECT, Request, Response, discover

HOST = "api.openalex.org"
LIVE_DOIS = ("10.7717/peerj.4375", "10.48550/arxiv.1102.1523")
PATHS = {doi: "/works/doi:" + doi + "?select=" + SELECT for doi in LIVE_DOIS}
IF_INDEX = 42
BODY_MAX = MAX_BODY
HEADER_MAX = 32 * 1024
SECOND_NS = 1_000_000_000
RATE_NAMES = {
    "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-credits-used",
    "x-ratelimit-reset", "x-ratelimit-limit-usd", "x-ratelimit-remaining-usd",
    "x-ratelimit-cost-usd", "retry-after",
}
ENV_CONFLICT = {
    "http_proxy", "https_proxy", "all_proxy", "ssl_cert_file", "ssl_cert_dir", "sslkeylogfile"
}


class Stop(Exception):
    """A fixed transport error code."""


def digest(value):
    return hashlib.sha256(value).hexdigest()


def remaining(deadline):
    value = deadline - time.monotonic()
    if value <= 0:
        raise Stop("TIMEOUT")
    return value


def check_proxy():
    _require_windows("proxy inspection")
    if any(name.lower() in ENV_CONFLICT and val.strip() for name, val in os.environ.items()):
        raise Stop("PROXY_OR_TLS_ENV_CONFLICT")
    key_name = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key_name) as key:
                for field in ("ProxyEnable", "AutoConfigURL"):
                    try:
                        value, _ = winreg.QueryValueEx(key, field)
                    except FileNotFoundError:
                        continue
                    if value:
                        raise Stop("WININET_EXPLICIT_PROXY_OR_PAC")
        except FileNotFoundError:
            continue

    class ProxyInfo(ctypes.Structure):
        _fields_ = [("access", wintypes.DWORD), ("proxy", ctypes.c_void_p),
                    ("bypass", ctypes.c_void_p)]

    winhttp = ctypes.WinDLL("winhttp", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    get_config = winhttp.WinHttpGetDefaultProxyConfiguration
    get_config.argtypes = [ctypes.POINTER(ProxyInfo)]
    get_config.restype = wintypes.BOOL
    info = ProxyInfo()
    try:
        if not get_config(ctypes.byref(info)):
            raise Stop("WINHTTP_PROXY_UNKNOWN")
        if info.access != 1 or info.proxy:
            raise Stop("WINHTTP_PROXY_CONFIGURED")
    finally:
        for addr in (info.proxy, info.bypass):
            if addr:
                kernel32.GlobalFree(addr)


def check_alias():
    _require_windows("interface inspection")
    iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)
    index_to_luid = iphlp.ConvertInterfaceIndexToLuid
    index_to_luid.argtypes = [wintypes.ULONG, ctypes.POINTER(ctypes.c_uint64)]
    index_to_luid.restype = wintypes.ULONG
    to_alias = iphlp.ConvertInterfaceLuidToAlias
    to_alias.argtypes = [ctypes.POINTER(ctypes.c_uint64), wintypes.LPWSTR, ctypes.c_size_t]
    to_alias.restype = wintypes.ULONG
    luid = ctypes.c_uint64()
    alias = ctypes.create_unicode_buffer(257)
    if index_to_luid(IF_INDEX, ctypes.byref(luid)) or to_alias(ctypes.byref(luid), alias, len(alias)):
        raise Stop("INTERFACE_IDENTITY_UNKNOWN")
    if alias.value.casefold() != "mihomo":
        raise Stop("INTERFACE_IDENTITY_MISMATCH")
    return iphlp, luid.value


def interface_for(iphlp, family, address):
    bits = struct.pack("<H", family) + struct.pack("!H", 443)
    addr = socket.inet_pton(family, address[0])
    if family == socket.AF_INET:
        bits += addr + bytes(8)
    else:
        bits += bytes(4) + addr + struct.pack("<I", address[3])
    sockaddr = ctypes.create_string_buffer(bits)
    index = wintypes.DWORD()
    best = iphlp.GetBestInterfaceEx
    best.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    best.restype = wintypes.DWORD
    if best(ctypes.byref(sockaddr), ctypes.byref(index)):
        return None
    return index.value


def select_route(iphlp):
    results = socket.getaddrinfo(HOST + ".", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    routes = set()
    for family, _, _, _, address in results:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        ip = ipaddress.ip_address(address[0])
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            continue
        index = interface_for(iphlp, family, address)
        routes.add(index)
        if index == IF_INDEX:
            return family, address
    raise Stop("ROUTE_MISMATCH" if routes - {None} else "ROUTE_UNKNOWN")


def pin_interface(sock, family, *, configure=True):
    # Winsock *_UNICAST_IF. IPv4 expects network order, IPv6 host order.
    level = socket.IPPROTO_IP if family == socket.AF_INET else socket.IPPROTO_IPV6
    encoded = struct.pack("!I" if family == socket.AF_INET else "<I", IF_INDEX)
    try:
        if configure:
            sock.setsockopt(level, 31, encoded)
        if struct.unpack("<I", sock.getsockopt(level, 31, 4))[0] != IF_INDEX:
            raise Stop("INTERFACE_BIND_MISMATCH")
    except OSError as exc:
        raise Stop("INTERFACE_BIND_UNAVAILABLE") from exc


class BoundedReader(io.RawIOBase):
    """Deliver at most the fixed plaintext HTTP allowance to the HTTP parser."""

    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.count = 0
        self.headers = True

    def makefile(self, mode):
        if mode != "rb":
            raise Stop("HTTP_STREAM_MODE")
        return self

    def read(self, size=-1):
        if size < 0:
            raise Stop("UNBOUNDED_HTTP_READ")
        chunks = bytearray()
        while len(chunks) < size:
            ceiling = HEADER_MAX if self.headers else BODY_MAX
            if self.count >= ceiling:
                raise Stop("RESPONSE_BUDGET")
            self.sock.settimeout(remaining(self.deadline))
            chunk = self.sock.recv(min(size - len(chunks), ceiling - self.count))
            if not chunk:
                break
            self.count += len(chunk)
            chunks.extend(chunk)
        return bytes(chunks)

    def read1(self, size):
        return self.read(size)


def clean_rate(headers):
    result = {}
    for name in sorted(RATE_NAMES):
        values = headers.get_all(name, [])
        if len(values) == 1 and re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,12})?", values[0]):
            result[name] = values[0]
        elif (name == "retry-after" and len(values) == 1
              and re.fullmatch(r"[A-Za-z0-9,: ]{1,64}", values[0])):
            result[name] = values[0]
    return result


def receive(reader, evidence, body):
    message = http.client.HTTPResponse(reader, method="GET")
    try:
        message.begin()
        evidence["http_status"] = message.status
        evidence["http_version"] = message.version
        evidence["headers"] = clean_rate(message.headers)
        reader.headers = False
        length = message.headers.get_all("content-length", [])
        transfer = message.headers.get_all("transfer-encoding", [])
        encodings = message.headers.get_all("content-encoding", [])
        if len(length) > 1 or len(transfer) > 1 or (length and transfer):
            raise Stop("AMBIGUOUS_HTTP_FRAMING")
        if length and not re.fullmatch(r"[0-9]{1,16}", length[0]):
            raise Stop("INVALID_CONTENT_LENGTH")
        if transfer and transfer[0].lower() != "chunked":
            raise Stop("UNSUPPORTED_TRANSFER_ENCODING")
        if length and int(length[0]) > BODY_MAX - reader.count:
            raise Stop("RESPONSE_BUDGET")
        types = message.headers.get_all("content-type", [])
        media_type = types[0].partition(";")[0].strip().lower() if len(types) == 1 else ""
        if media_type != "application/json" and not media_type.endswith("+json"):
            if message.status == 200:
                raise Stop("NON_JSON_RESPONSE")
            evidence["body_state"] = "SKIPPED_NON_JSON_HTTP_ERROR"
            return
        if encodings and (len(encodings) != 1 or encodings[0].lower() != "identity"):
            raise Stop("UNSUPPORTED_CONTENT_ENCODING")
        while True:
            amount = min(8192, BODY_MAX - reader.count)
            if amount == 0:
                if message.length == 0 or message.isclosed():
                    break
                raise Stop("RESPONSE_BUDGET")
            block = message.read1(amount)
            if not block:
                if length and len(body) != int(length[0]):
                    raise Stop("TRUNCATED_RESPONSE")
                break
            body.extend(block)
        evidence["body_state"] = "COMPLETE"
    finally:
        message.close()


def emit(payload):
    print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")), flush=True)

@dataclass(frozen=True)
class Query:
    request: Request
    ticket: int
    deadline_ns: int


@dataclass(frozen=True)
class Receipt:
    query: Query
    origin: str
    path: str
    status: int | None
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    elapsed: float = 0.0
    error: str | None = None
    send_state: str = "NOT_SENT"
    stopped: bool = True
    network_observation: dict = field(default_factory=dict)


class CompletedPort:
    def __init__(self, receipt, mode):
        self.receipt = receipt
        self.mode = mode

    def get(self, origin, path, request, cancelled):
        if request != self.receipt.query.request:
            raise Stop("RECEIPT_BINDING")
        value = self.receipt
        ticks = max(1, min(512, int(value.elapsed * 10) + 1))
        return Response(value.origin, value.path, value.status, value.headers,
                        value.body, ticks, value.error)


class OpenAlexTransport:
    """Bind one exchange to one ticket, then apply the accepted R2 parser."""

    def __init__(self, exchange, *, mode, utc_clock=None):
        self.exchange = exchange
        self.mode = mode
        self.utc_clock = utc_clock or (lambda: datetime.now(timezone.utc))

    async def query(self, query, cancelled):
        req = query.request
        if req.doi not in PATHS or req.attempt != 1 or req.target != "A":
            raise Stop("UNAPPROVED_REQUEST")
        if cancelled.is_set():
            return Receipt(query, ORIGIN, PATHS[req.doi], None, error="CANCELLED"), None
        receipt = await self.exchange(query, cancelled)
        if receipt.query != query or receipt.origin != ORIGIN or receipt.path != PATHS[req.doi]:
            return receipt, None
        if not receipt.stopped or len(receipt.body) > BODY_MAX:
            return receipt, None
        result = discover(req, CompletedPort(receipt, self.mode), clock=self.utc_clock,
                          cancelled=cancelled.is_set)
        return receipt, result


async def next_message(proc, cancellation, deadline):
    line = asyncio.create_task(proc.stdout.readline())
    stop = asyncio.create_task(cancellation.wait())
    try:
        ready, _ = await asyncio.wait((line, stop), timeout=remaining(deadline),
                                      return_when=asyncio.FIRST_COMPLETED)
        if stop in ready:
            raise Stop("CANCELLED")
        if line not in ready:
            raise Stop("TIMEOUT")
        raw = line.result()
        if not raw:
            raise Stop("WORKER_NO_RESULT")
        if len(raw) > 400000:
            raise Stop("WORKER_PROTOCOL")
        return json.loads(raw)
    finally:
        for item in (line, stop):
            if not item.done():
                item.cancel()
        await asyncio.gather(line, stop, return_exceptions=True)


class WindowsExchange:
    """Supervise the one-shot DNS/TLS/GET worker with absolute monotonic deadlines."""

    def __init__(self, root):
        self.root = Path(root)

    async def __call__(self, query, cancelled):
        start = time.monotonic()
        limit = min(query.deadline_ns / SECOND_NS, start + 8)
        doi = query.request.doi
        if doi not in PATHS or cancelled.is_set() or start >= limit:
            return Receipt(query, ORIGIN, PATHS.get(doi, ""), None, error="NOT_ADMITTED")
        proc = None
        events = []
        done = None
        error = None
        stopped = True
        try:
            dispatch_token = issue_dispatch(self.root, doi, query.ticket)
        except DispatchDenied as denied:
            return Receipt(query, ORIGIN, PATHS[doi], None, error=denied.code)
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-S", "-B", "-X", "utf8", "-X",
                "pycache_prefix=" + str(self.root / "checks" / ".no-pycache"),
                str(Path(__file__).resolve()), "--worker", doi, repr(start), repr(limit),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=subprocess.DEVNULL, cwd=self.root / "owner-cwd",
                creationflags=subprocess.CREATE_NO_WINDOW, limit=400001,
            )
            if cancelled.is_set() or time.monotonic() >= min(start + 5, limit):
                raise Stop("CANCELLED" if cancelled.is_set() else "TIMEOUT")
            proc.stdin.write(WORKER_MARKER)
            proc.stdin.write((dispatch_token + "\n").encode("ascii"))
            await proc.stdin.drain()
            proc.stdin.close()
            while True:
                connected = any(event["stage"] == "tls_ready" for event in events)
                packet = await next_message(proc, cancelled, limit if connected else min(start + 5, limit))
                if packet.get("kind") == "done":
                    await asyncio.wait_for(proc.wait(), remaining(limit))
                    if proc.returncode != 0:
                        raise Stop("WORKER_ERROR")
                    done = packet
                    break
                if packet.get("kind") != "phase" or len(events) >= 8:
                    raise Stop("WORKER_PROTOCOL")
                events.append({k: val for k, val in packet.items() if k != "kind"})
        except Stop as exc:
            error = str(exc)
        except TimeoutError:
            error = "TIMEOUT"
        except (OSError, ValueError):
            error = "WORKER_ERROR"
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), 0.5)
                except TimeoutError:
                    stopped = False
        elapsed = max(0.0, time.monotonic() - start)
        stages = {event["stage"] for event in events}
        sent = ("LOCAL_SEND_COMPLETED" if "send_completed" in stages else
                "UNKNOWN" if "send_started" in stages or done is None and proc is not None else "NOT_SENT")
        fields = {"phases": events}
        if done is None:
            return Receipt(query, ORIGIN, PATHS[doi], None, elapsed=elapsed,
                           error=error or "WORKER_NO_RESULT", send_state=sent,
                           stopped=stopped, network_observation=fields)
        body = base64.b64decode(done.pop("body"), validate=True)
        fields.update({name: done[name] for name in (
            "wire_bytes", "body_state", "tls_version", "tls_leaf_sha256",
            "route_interface", "failed_phase") if name in done})
        fields["response_bytes"] = len(body)
        fields["response_sha256"] = digest(body) if body or done["body_state"] == "COMPLETE" else None
        if done["body_state"] not in {"COMPLETE", "SKIPPED_NON_JSON_HTTP_ERROR"}:
            body = b""
        status = done["http_status"]
        if status is not None:
            sent = "HTTP_RESPONSE_OBSERVED"
        return Receipt(query, ORIGIN, PATHS[doi], status, done.get("headers", {}), body,
                       elapsed, done.get("error"), sent, stopped, fields)


WORKER_MARKER = b"LM-OA-TRIAL worker\n"
APPROVAL_NAME = "live-trial-001.json"
DISPATCH_SCHEMA = "lm.oa.dispatch.v1"
DISPATCH_TTL_SECONDS = 30


class DispatchDenied(Exception):
    """A worker-side admission failure that must happen before any DNS lookup."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _read_small(path, limit):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise DispatchDenied("D_MISSING") from exc
    if len(raw) > limit:
        raise DispatchDenied("D_MALFORMED")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DispatchDenied("D_MALFORMED") from exc
    if not isinstance(parsed, dict):
        raise DispatchDenied("D_MALFORMED")
    return parsed, raw


def authorize_dispatch(doi, token, root):
    """Verify a single dispatch ticket. Runs before DNS, TLS and any socket.

    Denial happens for: no ticket, malformed ticket, wrong nonce, wrong DOI,
    missing/invalid grant, grant digest drift, queue-preview-drift, absent
    confirmation, expired ticket, exhausted quota, or replay.
    """
    root = Path(root)
    if not isinstance(token, str) or not token:
        raise DispatchDenied("D_MALFORMED")
    parts = token.split()
    if len(parts) != 2:
        raise DispatchDenied("D_MALFORMED")
    dispatch_id, nonce = parts
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", dispatch_id or ""):
        raise DispatchDenied("D_MALFORMED")
    if not re.fullmatch(r"[a-f0-9]{32}", nonce or ""):
        raise DispatchDenied("D_MALFORMED")

    spool = root / "var" / "dispatch"
    record_path = spool / (dispatch_id + ".json")
    claimed_path = spool / (dispatch_id + ".claimed")
    if claimed_path.exists():
        raise DispatchDenied("D_REPLAY")
    if record_path.is_symlink():
        raise DispatchDenied("D_MALFORMED")

    record, _ = _read_small(record_path, 16384)
    if record.get("schema") != DISPATCH_SCHEMA:
        raise DispatchDenied("D_MALFORMED")
    if record.get("nonce") != nonce:
        raise DispatchDenied("D_NONCE")
    if record.get("doi") != doi:
        raise DispatchDenied("D_DOI")

    approval, approval_raw = _read_small(root / "approval" / APPROVAL_NAME, 32768)
    if record.get("grant_sha256") != digest(approval_raw):
        raise DispatchDenied("D_GRANT_HASH")
    if approval.get("schema") != "lm.oa.live-grant.v1":
        raise DispatchDenied("D_GRANT")
    if approval.get("target") != "A":
        raise DispatchDenied("D_GRANT_SCOPE")
    try:
        grant_expiry = datetime.fromisoformat(str(approval.get("expires_at")))
    except ValueError as exc:
        raise DispatchDenied("D_GRANT") from exc
    if grant_expiry.tzinfo is None or grant_expiry <= datetime.now(timezone.utc):
        raise DispatchDenied("D_GRANT_EXPIRED")
    if doi not in (approval.get("dois") or []):
        raise DispatchDenied("D_GRANT_SCOPE")
    for key in ("batch_id", "queue_sha256", "preview_sha256"):
        if record.get(key) != approval.get(key):
            raise DispatchDenied("D_BINDING")

    confirmation = record.get("confirmation")
    if (not isinstance(confirmation, dict) or not confirmation.get("at")
            or confirmation.get("scope") != "SINGLE_REQUEST"):
        raise DispatchDenied("D_CONFIRMATION")

    try:
        expires = datetime.fromisoformat(str(record.get("expires_at")))
    except ValueError as exc:
        raise DispatchDenied("D_MALFORMED") from exc
    if expires.tzinfo is None or expires <= datetime.now(timezone.utc):
        raise DispatchDenied("D_EXPIRED")
    try:
        quota = int(record.get("quota_remaining"))
    except (TypeError, ValueError) as exc:
        raise DispatchDenied("D_MALFORMED") from exc
    if quota < 1:
        raise DispatchDenied("D_QUOTA")

    try:
        os.replace(record_path, claimed_path)
    except OSError as exc:
        raise DispatchDenied("D_REPLAY") from exc

    used = False

    def _send(start, limit):
        """Network body. Single-use: a second call is refused (P3-01)."""
        nonlocal used
        if used:
            raise DispatchDenied("D_REPLAY")
        used = True
        evidence = {"kind": "done", "error": None, "http_status": None, "body_state": "NOT_READ"}
        body = bytearray()
        reader = None
        phase = "preflight"
        try:
            check_proxy()
            iphlp, luid = check_alias()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_default_certs(ssl.Purpose.SERVER_AUTH)
            connect_limit = min(start + 5, limit)
            remaining(connect_limit)
            phase = "dns"
            emit({"kind": "phase", "stage": phase})
            family, address = select_route(iphlp)
            remaining(connect_limit)
            phase = "connect_tls"
            emit({"kind": "phase", "stage": phase, "route_interface": IF_INDEX,
                  "address_family": 4 if family == socket.AF_INET else 6})
            with socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP) as raw:
                pin_interface(raw, family)
                if interface_for(iphlp, family, address) != IF_INDEX:
                    raise Stop("ROUTE_CHANGED")
                raw.settimeout(remaining(connect_limit))
                raw.connect(address)
                if raw.getpeername()[:2] != address[:2]:
                    raise Stop("PEER_ADDRESS_MISMATCH")
                raw.settimeout(remaining(connect_limit))
                with context.wrap_socket(raw, server_hostname=HOST) as tls:
                    remaining(connect_limit)
                    cert = tls.getpeercert(binary_form=True)
                    if not cert or tls.getpeername()[:2] != address[:2]:
                        raise Stop("TLS_PEER_UNKNOWN")
                    if check_alias()[1] != luid or interface_for(iphlp, family, address) != IF_INDEX:
                        raise Stop("ROUTE_CHANGED")
                    pin_interface(tls, family, configure=False)
                    evidence.update(tls_version=tls.version(), tls_leaf_sha256=digest(cert),
                                    peer_ip=address[0], route_interface=IF_INDEX,
                                    transport="MIHOMO_SYSTEM_TUNNEL")
                    emit({"kind": "phase", "stage": "tls_ready", "route_interface": IF_INDEX,
                          "peer_ip": address[0], "tls_version": tls.version(),
                          "tls_leaf_sha256": digest(cert)})
                    request = (f"GET {PATHS[doi]} HTTP/1.1\r\nHost: {HOST}\r\n"
                               "Accept: application/json\r\nAccept-Encoding: identity\r\n"
                               "User-Agent: LiteratureManager-LIVE-001\r\nConnection: close\r\n\r\n")
                    phase = "send"
                    emit({"kind": "phase", "stage": "send_started"})
                    tls.settimeout(remaining(limit))
                    tls.sendall(request.encode("ascii"))
                    emit({"kind": "phase", "stage": "send_completed"})
                    phase = "response"
                    reader = BoundedReader(tls, limit)
                    receive(reader, evidence, body)
                    remaining(limit)
        except Stop as exc:
            evidence["error"] = str(exc)
        except (TimeoutError, socket.timeout):
            evidence["error"] = "TIMEOUT"
        except ssl.SSLCertVerificationError:
            evidence["error"] = "TLS_CERTIFICATE_REJECTED"
        except ssl.SSLError:
            evidence["error"] = "TLS_ERROR"
        except socket.gaierror:
            evidence["error"] = "DNS_ERROR"
        except (OSError, http.client.HTTPException, ValueError) as exc:
            evidence["error"] = "TRANSPORT_ERROR"
            if isinstance(getattr(exc, "errno", None), int):
                evidence["os_error"] = exc.errno
        except Exception:
            evidence["error"] = "WORKER_ERROR"
        if evidence["error"]:
            evidence["body_state"] = "PARTIAL" if body else "NOT_READ"
        evidence.update(failed_phase=phase if evidence["error"] else None,
                        wire_bytes=reader.count if reader else 0,
                        elapsed_seconds=round(time.monotonic() - start, 6),
                        body=base64.b64encode(body).decode("ascii"))
    return _send


def issue_dispatch(root, doi, ticket):
    """Launcher side: write the single-use ticket the worker will verify."""
    root = Path(root)
    approval, raw = _read_small(root / "approval" / APPROVAL_NAME, 32768)
    if doi not in (approval.get("dois") or []):
        raise DispatchDenied("D_GRANT_SCOPE")
    spool = root / "var" / "dispatch"
    spool.mkdir(parents=True, exist_ok=True)
    dispatch_id = os.urandom(12).hex()
    nonce = os.urandom(16).hex()
    record = {
        "schema": DISPATCH_SCHEMA,
        "dispatch_id": dispatch_id,
        "nonce": nonce,
        "doi": doi,
        "ticket": ticket,
        "grant_sha256": digest(raw),
        "batch_id": approval.get("batch_id"),
        "queue_sha256": approval.get("queue_sha256"),
        "preview_sha256": approval.get("preview_sha256"),
        "confirmation": {"at": datetime.now(timezone.utc).isoformat(),
                         "scope": "SINGLE_REQUEST"},
        "quota_remaining": 1,
        "expires_at": (datetime.now(timezone.utc) +
                       timedelta(seconds=DISPATCH_TTL_SECONDS)).isoformat(),
    }
    with (spool / (dispatch_id + ".json")).open("xb") as stream:
        stream.write(json.dumps(record, sort_keys=True).encode("ascii"))
        stream.flush()
    return dispatch_id + " " + nonce


def main_entry(argv, stdin, root=None):
    """Worker entry: shape check, marker, then the admission gate, then network."""
    root = Path(root) if root is not None else Path(__file__).resolve().parent
    if (len(argv) != 5 or argv[1] != "--worker" or argv[2] not in PATHS):
        return 2
    if stdin.readline(64) != WORKER_MARKER:
        return 2
    try:
        token = stdin.readline(200).decode("ascii").strip()
    except UnicodeDecodeError:
        return 2
    try:
        start, limit = float(argv[3]), float(argv[4])
    except ValueError:
        return 2
    try:
        send = authorize_dispatch(argv[2], token, root)
    except DispatchDenied as denied:
        return 4 if denied.code == "D_REPLAY" else 3
    send(start, limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_entry(sys.argv, sys.stdin.buffer))
