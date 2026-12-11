"""DNS query response time (UDP), like SmokePing's DNS probe. Any valid reply counts, including NXDOMAIN."""
import asyncio
import math
import os
import re
import shutil
import socket
import ssl
import urllib.parse
import struct
import time

from .base import PartialFailure, Probe, register, spaced, to_result

try:  # DNS over QUIC needs the aioquic package (in requirements.txt); the other protocols don't
    from aioquic.asyncio import connect as quic_connect
    from aioquic.asyncio.protocol import QuicConnectionProtocol
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import ConnectionTerminated, StreamDataReceived, StreamReset
    import logging
    logging.getLogger("quic").setLevel(logging.CRITICAL)  # aioquic logs every failed handshake; the probe keeps the reason
except ImportError:
    quic_connect = None
    QuicConnectionProtocol = object

QTYPES = {"A": 1, "NS": 2, "CNAME": 5, "SOA": 6, "PTR": 12, "MX": 15, "TXT": 16, "AAAA": 28}


def build_query(qname, qtype):
    qid = int.from_bytes(os.urandom(2), "big")
    header = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)  # recursion desired
    labels = [l for l in qname.strip(".").split(".") if l]
    body = b"".join(bytes([len(l)]) + l.encode("idna") for l in labels) + b"\x00"
    return qid, header + body + struct.pack(">HH", QTYPES.get(qtype, 1), 1)


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, qid, fut):
        self.qid, self.fut = qid, fut  # fut is replaced for every attempt

    def datagram_received(self, data, addr):
        if len(data) >= 12 and int.from_bytes(data[:2], "big") == self.qid and data[2] & 0x80 and not self.fut.done():
            self.fut.set_result(time.perf_counter())

    def error_received(self, exc):
        if not self.fut.done():
            self.fut.set_exception(exc)


async def query_once(address, family, port, qname, qtype, timeout_s, tries=1):
    """Response time (ms) of one DNS query, or None. Like dig: without an answer within timeout_s the query is sent
    again (same id), up to `tries` times, and the time since the last send counts; a late answer to an earlier send
    also counts."""
    loop = asyncio.get_running_loop()
    qid, packet = build_query(qname, qtype)
    proto = _Proto(qid, loop.create_future())
    try:
        transport, _ = await loop.create_datagram_endpoint(
            lambda: proto, remote_addr=(address, port),
            family=socket.AF_INET if family == 4 else socket.AF_INET6)
    except OSError:
        return None
    try:
        for attempt in range(max(1, tries)):
            if attempt:
                proto.fut = loop.create_future()
            t0 = time.perf_counter()
            transport.sendto(packet)
            try:
                t1 = await asyncio.wait_for(asyncio.shield(proto.fut), timeout_s)
                return (t1 - t0) * 1000
            except asyncio.TimeoutError:
                continue
        return None
    except OSError:
        return None
    finally:
        transport.close()


_QUERY_TIME = re.compile(r"Query time:\s+([0-9.]+)\s+msec")


async def dig_once(address, family, port, qname, qtype, timeout_s, tries=1, tcp=False):
    """One query with dig, like SmokePing's DNS probe: the "Query time" dig reports (of the answered attempt; after a
    truncated UDP answer, of the TCP retry), or None without an answer."""
    wait = max(1, math.ceil(timeout_s))  # dig's +time takes whole seconds
    cmd = ["dig", f"-{family}", f"@{address}", "-p", str(port), qname, qtype, f"+tries={max(1, tries)}",
           f"+time={wait}", "+noall", "+stats"] + (["+tcp"] if tcp else [])
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), wait * max(1, tries) + 5)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    m = _QUERY_TIME.search(out.decode(errors="replace"))
    return float(m.group(1)) if m else None


PROTOCOLS = ("udp", "tcp", "dot", "doh", "doq")
DEFAULT_PORTS = {"udp": 53, "tcp": 53, "dot": 853, "doh": 443, "doq": 853}


def _why(e):
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"certificate not valid: {e.verify_message}"
    if isinstance(e, asyncio.TimeoutError):
        return "no answer within the timeout"
    if isinstance(e, asyncio.IncompleteReadError):
        return "the server closed the connection"
    if isinstance(e, ConnectionRefusedError):
        return "connection refused (is the port right?)"
    if isinstance(e, ssl.SSLError):
        return f"TLS failed: {e.reason or e}"
    return e.strerror if isinstance(e, OSError) and e.strerror else str(e) or e.__class__.__name__


def _left(conn):
    """How long the next attempt on this connection may wait: the timeout, or less near the deadline; None when the
    target's time in this round is up (the query then counts as lost without being sent)."""
    if conn.deadline is None:
        return conn.timeout_s
    left = conn.deadline - time.monotonic()
    return None if left < 0.05 else min(conn.timeout_s, left)


class Conn:
    """One connection to a DNS server over TCP, DoT (TLS) or DoH (HTTPS, HTTP/1.1), kept open during a round, like
    browsers and resolvers do: the response time is that of the query itself, not of the connection setup. A query
    that gets no answer closes the connection; the next query (or attempt) opens a new one."""

    def __init__(self, proto, address, family, port, tls_name, path, host_header, timeout_s):
        self.proto, self.address, self.family, self.port = proto, address, family, port
        self.tls_name, self.path, self.host_header, self.timeout_s = tls_name, path, host_header, timeout_s
        self.reader = self.writer = None
        self.lock = asyncio.Lock()
        self.error = None  # why the last query failed
        self.deadline = None  # time.monotonic() after which no attempts are made (see DnsProbe.budget)

    async def _connect(self, timeout_s):
        ctx = None
        if self.proto in ("dot", "doh"):
            ctx = ssl.create_default_context()  # the server's certificate is always checked
            if self.proto == "doh":
                ctx.set_alpn_protocols(["http/1.1"])
        self.reader, self.writer = await asyncio.wait_for(asyncio.open_connection(
            self.address, self.port, ssl=ctx, server_hostname=self.tls_name if ctx else None,
            family=socket.AF_INET if self.family == 4 else socket.AF_INET6), timeout_s)

    def close(self):
        if self.writer:
            self.writer.close()
        self.reader = self.writer = None

    async def query(self, qname, qtype, tries=1):
        for _ in range(max(1, tries)):
            async with self.lock:  # one query at a time on this connection
                wait = _left(self)
                if wait is None:
                    return None
                try:
                    if self.writer is None:
                        await self._connect(wait)
                        wait = _left(self) or 0.05
                    qid, packet = build_query(qname, qtype)
                    t0 = time.perf_counter()
                    await asyncio.wait_for(self._exchange(qid, packet), wait)
                    self.error = None
                    return (time.perf_counter() - t0) * 1000
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ssl.SSLError, ValueError) as e:
                    self.error = _why(e)
                    self.close()
        return None

    async def _exchange(self, qid, packet):
        if self.proto == "doh":
            return await self._doh(packet)
        self.writer.write(len(packet).to_bytes(2, "big") + packet)  # DNS over TCP and DoT: length-prefixed
        await self.writer.drain()
        while True:
            n = int.from_bytes(await self.reader.readexactly(2), "big")
            msg = await self.reader.readexactly(n)
            if len(msg) >= 12 and int.from_bytes(msg[:2], "big") == qid and msg[2] & 0x80:
                return

    async def _doh(self, packet):
        head = (f"POST {self.path} HTTP/1.1\r\nHost: {self.host_header}\r\nUser-Agent: PingScope\r\n"
                f"Content-Type: application/dns-message\r\nAccept: application/dns-message\r\n"
                f"Content-Length: {len(packet)}\r\n\r\n")
        self.writer.write(head.encode() + packet)
        await self.writer.drain()
        status = (await self.reader.readuntil(b"\r\n")).decode("latin-1").split()
        headers = {}
        while (line := await self.reader.readuntil(b"\r\n")) != b"\r\n":
            k, _, v = line.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip().lower()
        if "chunked" in headers.get("transfer-encoding", ""):
            body = b""
            while (size := int((await self.reader.readuntil(b"\r\n")).split(b";")[0], 16)):
                body += await self.reader.readexactly(size)
                await self.reader.readexactly(2)
            await self.reader.readuntil(b"\r\n")
        else:
            body = await self.reader.readexactly(int(headers.get("content-length", "0")))
        if headers.get("connection") == "close":
            self.close()
        if len(status) < 2 or status[1] != "200":
            raise ValueError(f"the server answered HTTP {status[1] if len(status) > 1 else '?'}")
        if len(body) < 12 or not body[2] & 0x80:
            raise ValueError("the answer is not a DNS message")


class _DoqProtocol(QuicConnectionProtocol):
    """DNS over QUIC (RFC 9250): every query on its own stream, as a 2-byte length and the message."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.waiting = {}  # stream id -> [future, received bytes]
        self.closed_reason = None

    def ask(self, packet):
        sid = self._quic.get_next_available_stream_id()
        fut = self._loop.create_future()
        self.waiting[sid] = [fut, b""]
        self._quic.send_stream_data(sid, len(packet).to_bytes(2, "big") + packet, end_stream=True)
        self.transmit()
        return fut

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.stream_id in self.waiting:
            w = self.waiting[event.stream_id]
            w[1] += event.data
            n = int.from_bytes(w[1][:2], "big") if len(w[1]) >= 2 else None
            if n is not None and len(w[1]) >= 2 + n:
                del self.waiting[event.stream_id]
                if not w[0].done():
                    w[0].set_result(w[1][2:2 + n])
            return
        if isinstance(event, StreamReset) and event.stream_id in self.waiting:
            fut = self.waiting.pop(event.stream_id)[0]
            if not fut.done():
                fut.set_exception(ValueError("the server reset the query"))
            return
        if isinstance(event, ConnectionTerminated):
            self.closed_reason = event.reason_phrase or f"connection closed (QUIC error {event.error_code})"
            for fut, _ in self.waiting.values():
                if not fut.done():
                    fut.set_exception(ValueError(self.closed_reason))
            self.waiting.clear()
        super().quic_event_received(event)


class QuicConn:
    """One DoQ connection per series per round, like Conn for DoT/DoH. A query without an answer doesn't close it
    (QUIC streams are independent); a closed connection is opened again for the next query."""

    def __init__(self, address, port, tls_name, timeout_s):
        self.address, self.port, self.tls_name, self.timeout_s = address, port, tls_name, timeout_s
        self.cm = self.client = None
        self.lock = asyncio.Lock()
        self.error = None
        self.deadline = None  # as Conn.deadline

    async def _connect(self, timeout_s):
        cfg = QuicConfiguration(is_client=True, alpn_protocols=["doq"], server_name=self.tls_name)
        if os.environ.get("SSL_CERT_FILE"):  # like Python's ssl: an own CA bundle (the default is certifi's)
            cfg.load_verify_locations(os.environ["SSL_CERT_FILE"])
        made = []  # the protocol object, for the reason when the handshake fails (aioquic raises a bare ConnectionError)
        self.cm = quic_connect(self.address, self.port, configuration=cfg,
                               create_protocol=lambda *a, **kw: made.append(_DoqProtocol(*a, **kw)) or made[-1])
        task = asyncio.ensure_future(self.cm.__aenter__())
        done, _ = await asyncio.wait({task}, timeout=timeout_s)
        if not done:
            # No answer to the handshake. Close it ourselves and let aioquic finish (cancelling the handshake would
            # leave futures with unretrieved errors behind).
            if made:
                made[-1].close()
            try:
                await asyncio.wait_for(task, 2)
            except BaseException:
                pass
            self.cm = self.client = None
            raise asyncio.TimeoutError()
        try:
            self.client = task.result()
        except ConnectionError as e:
            self.cm = self.client = None
            reason = made[-1].closed_reason if made else None
            raise ConnectionError(f"QUIC handshake failed: {reason}" if reason else "QUIC handshake failed") from e
        except BaseException:
            self.cm = self.client = None
            raise

    async def aclose(self):
        if self.cm is not None:
            try:
                await asyncio.wait_for(self.cm.__aexit__(None, None, None), 2)
            except Exception:
                pass
        self.cm = self.client = None

    async def query(self, qname, qtype, tries=1):
        for _ in range(max(1, tries)):
            async with self.lock:
                wait = _left(self)
                if wait is None:
                    return None
                try:
                    if self.client is None or self.client.closed_reason:
                        await self.aclose()
                        await self._connect(wait)
                        wait = _left(self) or 0.05
                    _, packet = build_query(qname, qtype)
                    packet = b"\0\0" + packet[2:]  # DoQ: message ID 0 (RFC 9250)
                    t0 = time.perf_counter()
                    data = await asyncio.wait_for(self.client.ask(packet), wait)
                    if len(data) < 12 or not data[2] & 0x80:
                        raise ValueError("the answer is not a DNS message")
                    self.error = None
                    return (time.perf_counter() - t0) * 1000
                except (OSError, asyncio.TimeoutError, ValueError, ConnectionError) as e:
                    self.error = _why(e)
        return None


def endpoint(t, address):
    """(tls_name, path, host_header, port) for a DoT/DoH target. DoH: the URL (default https://<host>/dns-query);
    DoT: the server name for the certificate (default: the target's host)."""
    proto, value = t.get("dns_proto") or "udp", (t.get("dns_endpoint") or "").strip()
    host = t.get("host") or address
    if proto == "doh":
        u = urllib.parse.urlsplit(value or f"https://{host}/dns-query")
        name = u.hostname or host
        port = t.get("port") or u.port or DEFAULT_PORTS["doh"]
        return name, (u.path or "/dns-query") + (f"?{u.query}" if u.query else ""), u.netloc or name, port
    return value or host, None, None, t.get("port") or DEFAULT_PORTS.get(proto, 53)


@register
class DnsProbe(Probe):
    name = "dns"
    label = "DNS query"
    description = "Response time of a DNS server for a query (UDP). Use the server's address as host."
    count_setting = "dns_count"
    fields = ("dns_query", "dns_type", "port")
    default_port = 53

    def tries(self, series, s):
        return series.target.get("dns_tries") or s.get("dns_tries", 1)

    def client(self, series, s):
        """builtin (our own queries) or dig (like SmokePing): the target's choice, else Settings → DNS client.
        DoT, DoH and DoQ always use the built-in client."""
        if self.proto(series) in ("dot", "doh", "doq"):
            return "builtin"
        return series.target.get("dns_client") or s.get("dns_client") or "builtin"

    @staticmethod
    def proto(series):
        return series.target.get("dns_proto") or "udp"

    errors = {}  # series key -> why its last round got no answers over TCP, DoT or DoH (shown by "Test now")

    def dig_available(self):
        return bool(shutil.which("dig"))

    def duration(self, series, s):
        n, spacing, timeout, tries = self.count(series, s), self.spacing_ms(series, s), self.timeout_ms(series, s), \
            self.tries(series, s)
        if self.proto(series) == "udp":
            return (n * spacing + timeout * tries) / 1000
        return self.budget(series, s) + (1 if self.proto(series) == "doq" else 0)  # DoQ: closing a failed attempt

    def budget(self, series, s):
        """TCP, DoT, DoH, DoQ: seconds this series gets per round. Its queries take turns on one connection, so a
        server that doesn't answer would make every later query wait for its own timeouts and attempts (minutes, and
        the whole round waits for it). After this, queries not yet answered count as lost."""
        n, spacing, timeout, tries = self.count(series, s), self.spacing_ms(series, s), self.timeout_ms(series, s), \
            self.tries(series, s)
        return (n * spacing + timeout * (tries + 1)) / 1000

    async def run(self, series, s):
        no_dig = [x for x in series if x.address and self.client(x, s) == "dig"] if not self.dig_available() else []
        no_quic = [x for x in series if x.address and self.proto(x) == "doq"] if quic_connect is None else []
        skip = {x.key for x in no_dig + no_quic}

        async def measure(x):
            cnt = self.count(x, s)
            if not x.address:
                return x.key, to_result([None] * cnt)
            t = x.target
            qname = t.get("dns_query") or "."
            qtype = t.get("dns_type") or ("NS" if qname == "." else "A")
            proto = self.proto(x)
            timeout = self.timeout_ms(x, s) / 1000
            tries = self.tries(x, s)
            if proto == "doq":
                tls_name, _, _, port = endpoint(t, x.address)
                qc = QuicConn(x.address, port, tls_name, timeout)
                qc.deadline = time.monotonic() + self.budget(x, s)
                try:
                    vals = await spaced(cnt, self.spacing_ms(x, s) / 1000, lambda: qc.query(qname, qtype, tries))
                finally:
                    await qc.aclose()
                if qc.error and all(v is None for v in vals):
                    self.errors[x.key] = qc.error
                else:
                    self.errors.pop(x.key, None)
                return x.key, to_result(vals)
            if proto in ("dot", "doh") or (proto == "tcp" and self.client(x, s) == "builtin"):
                tls_name, path, host_header, port = endpoint(t, x.address)
                conn = Conn(proto, x.address, x.family, port, tls_name, path, host_header, timeout)
                conn.deadline = time.monotonic() + self.budget(x, s)
                try:
                    vals = await spaced(cnt, self.spacing_ms(x, s) / 1000, lambda: conn.query(qname, qtype, tries))
                finally:
                    conn.close()
                if conn.error and all(v is None for v in vals):
                    self.errors[x.key] = conn.error
                else:
                    self.errors.pop(x.key, None)
                return x.key, to_result(vals)
            port = t.get("port") or 53
            if self.client(x, s) == "dig":
                tcp = proto == "tcp"
                once = lambda: dig_once(x.address, x.family, port, qname, qtype, timeout, tries, tcp)
            else:
                once = lambda: query_once(x.address, x.family, port, qname, qtype, timeout, tries)
            vals = await spaced(cnt, self.spacing_ms(x, s) / 1000, once)
            return x.key, to_result(vals)

        out = dict(await asyncio.gather(*[measure(x) for x in series if x.key not in skip]))
        if no_dig or no_quic:  # not measured: a gap instead of 100% loss
            why = ([f"dig is not installed (apt install bind9-dnsutils); {len(no_dig)} DNS series set to use dig were "
                    "not measured"] if no_dig else []) + \
                  ([f"DoQ needs the aioquic package (pip install aioquic); {len(no_quic)} DoQ series were not measured"]
                   if no_quic else [])
            raise PartialFailure(out, "; ".join(why))
        return out
