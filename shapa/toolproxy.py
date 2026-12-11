#!/usr/bin/env python3
"""The internet of a sandboxed tool: an HTTP forward proxy on a Unix socket that reaches public
addresses only.

``shapa tool rea`` starts it outside the sandbox (``toolproxy.py <socket>``), and socat inside
exposes the socket on 127.0.0.1:<toolrea.PROXY_PORT>, where the tool's HTTP_PROXY/HTTPS_PROXY
point. It takes `CONNECT host:port` (HTTPS and any other tunnel) and absolute-URI `http://`
requests (GET, POST, ...: forwarded in origin form with `Connection: close`). Each destination is
resolved once; an address that is loopback, private, link-local, multicast, unspecified,
reserved, not globally routable, or one of this machine's own interface addresses is refused with
403, and the proxy connects to an allowed address from that same lookup, never a second one, so DNS
rebinding can't turn a name into a local service.

It exits when its parent (the launcher) does, and logs only refusals and failures, to stderr
(stdout is the launcher's MCP channel). Standard library only and no import from this package:
it runs as a plain script under ``python3 -I``.
"""

from http import HTTPStatus
import ipaddress
import os
from pathlib import Path
import select
import socket
import socketserver
import sys
import threading
import time
from urllib.parse import urlsplit

HEAD_LIMIT = 64 * 1024
HEAD_SECONDS = 30.0
CONNECT_SECONDS = 15.0
CHUNK = 64 * 1024
FIB_TRIE = Path("/proc/net/fib_trie")  # IPv4 addresses on this machine's interfaces (`/32 host LOCAL`).
IF_INET6 = Path("/proc/net/if_inet6")
# Hop-by-hop headers dropped from a forwarded request (plus any that Connection names).
HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "proxy-authorization", "upgrade"}


class ProxyError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def interface_addresses(fib_trie=FIB_TRIE, if_inet6=IF_INET6):
    """This machine's own IPv4 and IPv6 addresses, read from /proc (empty where it's missing)."""
    found, last = set(), None
    try:
        for words in map(str.split, fib_trie.read_text().splitlines()):
            if words[:1] == ["|--"] and len(words) > 1:
                last = words[1]
            elif words[:1] == ["/32"] and "LOCAL" in words and last:
                found.add(ipaddress.ip_address(last))
    except (OSError, ValueError):
        pass
    try:
        for words in map(str.split, if_inet6.read_text().splitlines()):
            if words and len(words[0]) == 32:
                found.add(ipaddress.IPv6Address(int(words[0], 16)))
    except (OSError, ValueError):
        pass
    return frozenset(found)


def refusal(address, local=frozenset()):
    """Why the tool may not reach `address` (an ipaddress object), or None for a public one."""
    if getattr(address, "ipv4_mapped", None) is not None:
        address = address.ipv4_mapped  # ::ffff:127.0.0.1 is 127.0.0.1.
    checks = (("one of this machine's own addresses", address in local),
              ("loopback", address.is_loopback),
              ("link-local", address.is_link_local),
              ("multicast", address.is_multicast),
              ("unspecified", address.is_unspecified),
              ("reserved", address.is_reserved),
              ("private", address.is_private),
              ("not a public address", not address.is_global))
    return next((reason for reason, hit in checks if hit), None)


def split_host_port(text):
    """`host:port` or `[v6]:port` -> (host, port); ProxyError 400 when malformed."""
    if text.startswith("["):
        host, bracket, rest = text[1:].partition("]")
        port = rest[1:] if bracket and rest.startswith(":") else ""
    else:
        host, _, port = text.rpartition(":")
    if not host or not (port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
        raise ProxyError(400, f"expected host:port, got {text!r}")
    return host, int(port)


def parse_target(method, target):
    """(host, port, origin-form path or None for CONNECT) from the request line."""
    if method == "CONNECT":
        return (*split_host_port(target), None)
    parts = urlsplit(target)
    if parts.scheme == "https":
        raise ProxyError(400, "send https:// requests through CONNECT")
    if parts.scheme != "http" or not parts.hostname:
        raise ProxyError(400, f"this proxy takes CONNECT or absolute http:// URIs, not {target!r}")
    try:
        port = parts.port or 80
    except ValueError:
        raise ProxyError(400, f"bad port in {target!r}") from None
    return parts.hostname, port, (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


def parse_head(head):
    """(method, target, version, [(name, value), ...]) from the bytes before the blank line."""
    lines = head.decode("latin-1").split("\r\n")
    words = lines[0].split(" ")
    if len(words) != 3 or not words[2].startswith("HTTP/"):
        raise ProxyError(400, f"bad request line {lines[0]!r}")
    headers = []
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon or not name.strip() or name != name.strip():
            raise ProxyError(400, f"bad header line {line!r}")
        headers.append((name, value.strip()))
    return words[0], words[1], words[2], headers


def read_head(sock, limit=HEAD_LIMIT):
    """(head, bytes already read past it) once the client's request head is in."""
    data = b""
    while b"\r\n\r\n" not in data:
        if len(data) > limit:
            raise ProxyError(431, "request head too large")
        chunk = sock.recv(CHUNK)
        if not chunk:
            raise ProxyError(400, "connection closed before the request head ended")
        data += chunk
    head, rest = data.split(b"\r\n\r\n", 1)
    return head, rest


def destination(host, port, getaddrinfo=socket.getaddrinfo, local=None, refuse=refusal):
    """Resolve `host` once and keep the addrinfo entries the tool may connect to;
    ProxyError 403 when there are none, 502 when it doesn't resolve."""
    local = interface_addresses() if local is None else local
    try:
        infos = getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise ProxyError(502, f"{host} does not resolve: {error}") from None
    allowed, refused = [], []
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        reason = refuse(address, local)
        if reason:
            refused.append(f"{address} ({reason})")
        else:
            allowed.append(info)
    if not allowed:
        raise ProxyError(403, f"{host} resolves to {', '.join(refused) or 'nothing'}: this proxy reaches"
                              " public addresses only")
    return allowed


def connect(infos):
    """A socket connected to the first reachable resolved address (no lookup here)."""
    failure = None
    for family, kind, proto, _, address in infos:
        upstream = socket.socket(family, kind, proto)
        upstream.settimeout(CONNECT_SECONDS)
        try:
            upstream.connect(address)
        except OSError as error:
            upstream.close()
            failure = error
            continue
        upstream.settimeout(None)
        return upstream
    raise ProxyError(502, f"could not connect: {failure}")


def forwarded_head(method, path, version, headers, host, port):
    """The request as the origin server gets it: origin form, hop-by-hop headers out, `Connection: close`."""
    named = {token.strip().lower() for name, value in headers if name.lower() == "connection"
             for token in value.split(",")}
    kept = [(name, value) for name, value in headers if name.lower() not in HOP_BY_HOP | named]
    if not any(name.lower() == "host" for name, _ in kept):
        kept.insert(0, ("Host", host if port == 80 else f"{host}:{port}"))
    lines = [f"{method} {path} {version}", *(f"{name}: {value}" for name, value in kept), "Connection: close"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def relay(client, upstream):
    """Copy both ways until the upstream side ends (or either side fails)."""
    sources = [client, upstream]
    try:
        while True:
            readable, _, _ = select.select(sources, [], [])
            for source in readable:
                sink = upstream if source is client else client
                data = source.recv(CHUNK)
                if data:
                    sink.sendall(data)
                elif source is upstream:
                    return
                else:
                    sources.remove(client)  # The client is done sending; keep reading the reply.
                    upstream.shutdown(socket.SHUT_WR)
    except OSError:
        return


def error_reply(status, message):
    body = (message + "\n").encode()
    head = (f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\nContent-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n")
    return head.encode() + body


def handle(client, getaddrinfo=socket.getaddrinfo, local=None, refuse=refusal, log=sys.stderr):
    """Serve one client connection to the end."""
    request = "request"
    try:
        client.settimeout(HEAD_SECONDS)
        head, rest = read_head(client)
        client.settimeout(None)
        method, target, version, headers = parse_head(head)
        request = f"{method} {target}"
        host, port, path = parse_target(method, target)
        with connect(destination(host, port, getaddrinfo, local, refuse)) as upstream:
            if path is None:
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                upstream.sendall(rest)
            else:
                upstream.sendall(forwarded_head(method, path, version, headers, host, port) + rest)
            relay(client, upstream)
    except ProxyError as error:
        print(f"tool proxy:{error.status} for {request}: {error}", file=log)
        try:
            client.sendall(error_reply(error.status, str(error)))
        except OSError:
            pass
    except OSError:
        pass  # The client went away.


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        handle(self.request)


def exit_with_parent(parent, interval=1.0):
    """Exit once the launcher that started this process is gone."""
    def watch():
        while os.getppid() == parent:
            time.sleep(interval)
        os._exit(0)
    threading.Thread(target=watch, daemon=True).start()


def main(args):
    if len(args) != 1:
        print("usage: toolproxy.py <socket-path>", file=sys.stderr)
        return 2
    exit_with_parent(os.getppid())
    with Server(args[0], Handler) as server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
