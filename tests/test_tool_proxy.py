"""The public-only proxy of `shapa tool rea`, driven through `handle` with a fake client and a fake upstream,
so the policy (what is refused, how often a name is resolved, which address is connected to) is tested without
a socket. The tests with real sockets skip where the sandbox forbids creating one."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from shapa import toolproxy


def sockets_allowed() -> bool:
    try:
        for family in (socket.AF_INET, socket.AF_UNIX):
            socket.socket(family).close()
        return True
    except OSError:
        return False


needs_sockets = pytest.mark.skipif(not sockets_allowed(), reason="this sandbox forbids creating sockets")


class FakeResolver:
    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, host, port, type=0):
        self.calls.append(host)
        if host not in self.table:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        out = []
        for address in self.table[host]:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            sockaddr = (address, port, 0, 0) if family == socket.AF_INET6 else (address, port)
            out.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
        return out


class FakeClient:
    def __init__(self, request: bytes):
        self.chunks, self.sent = [request], b""

    def settimeout(self, value):
        pass

    def recv(self, size):
        return self.chunks.pop(0) if self.chunks else b""

    def sendall(self, data):
        self.sent += data


class FakeUpstream:
    def __init__(self):
        self.sent = b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def sendall(self, data):
        self.sent += data


class Log:
    def __init__(self):
        self.lines = []

    def write(self, text):
        self.lines.append(text)


def serve(request: bytes, resolver, monkeypatch, local=frozenset(), refuse=toolproxy.refusal):
    """Run one request; (reply to the client, what was sent upstream or None, the infos it connected to)."""
    upstream, connected = FakeUpstream(), []

    def connect(infos):
        connected.append(infos)
        return upstream

    monkeypatch.setattr(toolproxy, "connect", connect)
    monkeypatch.setattr(toolproxy, "relay", lambda client, up: None)
    client, log = FakeClient(request), Log()
    toolproxy.handle(client, resolver, local, refuse, log)
    return client.sent, (upstream.sent if connected else None), connected


def allow_all(address, local):
    return None


class TestRefusals:
    @pytest.mark.parametrize("host", ["127.0.0.1", "10.1.2.3", "192.168.0.9", "169.254.169.254", "[::1]",
                                      "[::ffff:127.0.0.1]", "[fd00::1]", "0.0.0.0"])
    def test_a_literal_non_public_destination_is_refused(self, host, monkeypatch):
        resolver = FakeResolver({host.strip("[]"): [host.strip("[]")]})
        reply, sent, connected = serve(f"CONNECT {host}:80 HTTP/1.1\r\n\r\n".encode(), resolver, monkeypatch)
        assert reply.startswith(b"HTTP/1.1 403") and not connected

    def test_a_name_that_resolves_to_any_non_public_address_alone_is_refused(self, monkeypatch):
        resolver = FakeResolver({"mixed.test": ["127.0.0.1", "10.0.0.1"]})
        reply, _, connected = serve(b"CONNECT mixed.test:80 HTTP/1.1\r\n\r\n", resolver, monkeypatch)
        assert reply.startswith(b"HTTP/1.1 403") and not connected

    def test_only_the_public_answers_of_a_mixed_name_are_connected_to(self, monkeypatch):
        resolver = FakeResolver({"mixed.test": ["127.0.0.1", "93.184.216.34"]})
        reply, _, connected = serve(b"CONNECT mixed.test:80 HTTP/1.1\r\n\r\n", resolver, monkeypatch)
        assert reply.startswith(b"HTTP/1.1 200")
        assert [info[4][0] for info in connected[0]] == ["93.184.216.34"]

    def test_the_number_forms_the_system_resolver_accepts_are_refused_after_resolution(self, monkeypatch):
        # inet_aton forms of 127.0.0.1: decimal, hex, octal, short. The real resolver turns each into
        # 127.0.0.1 without a network, and the answer, not the spelling, is judged.
        for spelling in ("2130706433", "0x7f000001", "0177.0.0.1", "127.1", "localhost", "LOCALHOST", "localhost."):
            reply, _, connected = serve(f"CONNECT {spelling}:80 HTTP/1.1\r\n\r\n".encode(), socket.getaddrinfo,
                                        monkeypatch)
            assert reply.startswith((b"HTTP/1.1 403", b"HTTP/1.1 502")) and not connected, spelling

    def test_userinfo_does_not_hide_the_host(self, monkeypatch):
        reply, _, connected = serve(b"GET http://good.test" + b"@" + b"127.0.0.1:8080/ HTTP/1.1\r\n\r\n",
                                    FakeResolver({"127.0.0.1": ["127.0.0.1"]}), monkeypatch)
        assert reply.startswith(b"HTTP/1.1 403") and not connected

    def test_https_absolute_uris_are_refused_not_downgraded(self, monkeypatch):
        reply, _, connected = serve(b"GET https://example.test/ HTTP/1.1\r\n\r\n", FakeResolver({}), monkeypatch)
        assert reply.startswith(b"HTTP/1.1 400") and not connected

    def test_an_unresolvable_name_is_502_and_garbage_is_400_and_a_huge_head_is_431(self, monkeypatch):
        assert serve(b"CONNECT nope.test:443 HTTP/1.1\r\n\r\n", FakeResolver({}), monkeypatch)[0].startswith(b"HTTP/1.1 502")
        assert serve(b"garbage\r\n\r\n", FakeResolver({}), monkeypatch)[0].startswith(b"HTTP/1.1 400")
        assert serve(b"GET http://x/ HTTP/1.1\r\nA: " + b"a" * 70000, FakeResolver({}), monkeypatch)[0].startswith(
            b"HTTP/1.1 431")


class TestRebinding:
    def test_a_name_is_resolved_once_and_the_connection_uses_that_answer(self, monkeypatch):
        class Rebinding(FakeResolver):
            def __call__(self, host, port, type=0):
                answer = super().__call__(host, port, type)
                self.table[host] = ["127.0.0.1"]  # the second answer an attacker's DNS would give
                return answer

        resolver = Rebinding({"rebind.test": ["93.184.216.34"]})
        reply, sent, connected = serve(b"GET http://rebind.test/x HTTP/1.1\r\nHost: rebind.test\r\n\r\n", resolver,
                                       monkeypatch)
        assert resolver.calls == ["rebind.test"]
        assert [info[4][0] for info in connected[0]] == ["93.184.216.34"]
        assert sent.startswith(b"GET /x HTTP/1.1\r\n")

    def test_a_first_answer_that_is_local_is_refused_even_if_a_later_one_would_be_public(self, monkeypatch):
        class Flipping(FakeResolver):
            def __call__(self, host, port, type=0):
                answer = super().__call__(host, port, type)
                self.table[host] = ["93.184.216.34"]
                return answer

        resolver = Flipping({"flip.test": ["127.0.0.1"]})
        reply, _, connected = serve(b"CONNECT flip.test:80 HTTP/1.1\r\n\r\n", resolver, monkeypatch)
        assert reply.startswith(b"HTTP/1.1 403") and not connected and resolver.calls == ["flip.test"]

    def test_connect_forwards_what_the_client_already_sent_after_the_head(self, monkeypatch):
        resolver = FakeResolver({"ok.test": ["93.184.216.34"]})
        reply, sent, _ = serve(b"CONNECT ok.test:443 HTTP/1.1\r\n\r\nhello", resolver, monkeypatch)
        assert reply.startswith(b"HTTP/1.1 200 Connection Established") and sent == b"hello"


@needs_sockets
class TestRealSockets:
    def test_a_local_origin_is_never_reached_through_a_name(self):
        hits = []
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        threading.Thread(target=lambda: hits.append(server.accept()), daemon=True).start()
        client, peer = socket.socketpair()
        resolver = FakeResolver({"internal.test": ["127.0.0.1"]})
        thread = threading.Thread(target=toolproxy.handle, args=(peer, resolver, frozenset(), toolproxy.refusal, Log()))
        thread.start()
        client.sendall(f"CONNECT internal.test:{port} HTTP/1.1\r\n\r\n".encode())
        client.settimeout(10)
        assert client.recv(65536).startswith(b"HTTP/1.1 403")
        thread.join(10)
        server.close()
        assert hits == []

    def test_the_real_proxy_process_serves_a_unix_socket_and_refuses_loopback(self, tmp_path):
        sock_path = str(tmp_path / "p.sock")
        process = subprocess.Popen([sys.executable, "-I", str(Path(toolproxy.__file__)), sock_path],
                                   stderr=subprocess.PIPE)
        try:
            for _ in range(100):
                if os.path.exists(sock_path):
                    break
                time.sleep(0.05)
            client = socket.socket(socket.AF_UNIX)
            client.connect(sock_path)
            client.sendall(b"CONNECT localhost:80 HTTP/1.1\r\n\r\n")
            assert client.recv(65536).startswith(b"HTTP/1.1 403")
            client.close()
        finally:
            process.kill()
            process.wait()
