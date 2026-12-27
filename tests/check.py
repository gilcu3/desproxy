#!/usr/bin/env python3
import base64
import fcntl
import hashlib
import os
import pty
import re
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
TIMEOUT = 5
OK = b"HTTP/1.1 200 OK\r\n\r\n"
NONCE = b"8fab6d7af76d4f458238cb7b42b17be2"
ADDRESS = b"\x0a\x00\x00\x09\x00\x50"
SERVERS = ("desproxy", "desproxy-socksserver")
ISOLATED = "--isolated" in sys.argv


def md5(*parts):
    return hashlib.md5(b":".join(parts)).hexdigest().encode()


def receive(sock, size):
    data = b""
    try:
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                break
            data += chunk
    except ConnectionResetError:
        pass
    return data


def connect(port, timeout=TIMEOUT):
    return socket.create_connection(("127.0.0.1", port), timeout)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def environment(credentials):
    env = dict(os.environb)
    env.pop(b"USER_AGENT", None)
    env.update({b"LC_ALL": b"C", b"MALLOC_PERTURB_": b"165", b"PROXY_USER": credentials})
    return env


def check_exit(program, returncode, output):
    if returncode is not None and returncode < 0:
        raise AssertionError(f"{program} was killed by signal {-returncode}")
    if re.search(rb"AddressSanitizer|LeakSanitizer|runtime error", output):
        raise AssertionError(output.decode(errors="replace"))


class Proxy:
    def __init__(self, scheme=None, credentials=b"user:pass", realm=b"test", nonce=NONCE,
                 before=b"", page=b"", piece=None, reply=None, hold=False):
        self.scheme, self.credentials = scheme, credentials[:255]
        self.realm, self.nonce = realm, nonce
        self.before, self.page, self.piece = before, page, piece
        self.reply, self.hold = reply, hold
        self.requests = []
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=100)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            client = self.listener.accept()[0]
            threading.Thread(target=self.handle, args=(client,), daemon=True).start()

    def handle(self, client):
        with client:
            try:
                request = b""
                while b"\r\n\r\n" not in request:
                    chunk = client.recv(65536)
                    if not chunk:
                        return
                    request += chunk
                self.requests.append(request)
                if self.reply is None and self.authorized(request):
                    client.sendall(OK)
                    self.tunnel(client)
                else:
                    self.refuse(client)
            except (OSError, ValueError):
                pass

    def refuse(self, client):
        reply = self.challenge() if self.reply is None else self.reply
        size = self.piece or len(reply) or 1
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for start in range(0, len(reply), size):
            client.sendall(reply[start:start + size])
            if self.piece:
                time.sleep(0.005)
        if self.hold:
            client.recv(1)

    def challenge(self):
        if self.scheme == "basic":
            header = b'Basic realm="%s"' % self.realm
        else:
            header = b'Digest realm="%s", nonce="%s", qop="auth"' % (self.realm, self.nonce)
        return (b"HTTP/1.1 407 Proxy Authentication Required\r\n" + self.before
                + b"Proxy-Authenticate: " + header + b"\r\n\r\n" + self.page)

    def authorized(self, request):
        if self.scheme is None:
            return True
        header = re.search(rb"^proxy-authorization: (\w+) (.*?)\r$", request, re.I | re.M)
        if header is None:
            return False
        if self.scheme == "basic":
            return base64.b64decode(header[2], validate=True) == self.credentials
        fields = {name: quoted or plain for name, quoted, plain
                  in re.findall(rb'(\w+)=(?:"([^"]*)"|([^,\s]+))', header[2])}
        user, _, password = self.credentials.partition(b":")
        response = md5(md5(user, self.realm, password), self.nonce, fields[b"nc"],
                       fields[b"cnonce"], fields[b"qop"], md5(b"CONNECT", fields[b"uri"]))
        expected = {b"username": user, b"realm": self.realm, b"nonce": self.nonce,
                    b"response": response}
        return all(fields[name] == value for name, value in expected.items())

    def tunnel(self, client):
        while True:
            data = client.recv(4096)
            if not data:
                break
            client.sendall(b"echo:" + data)


class DnsProxy(Proxy):
    size = 20

    def answer(self, query):
        return query + b"A" * (self.size - len(query))

    def tunnel(self, client):
        query = receive(client, struct.unpack(">H", receive(client, 2))[0])
        answer = self.answer(query)
        client.sendall(struct.pack(">H", len(answer)) + answer)


class Server:
    def __init__(self, program, proxy, descriptors=None):
        self.program, self.port, self.output = program, free_port(), b""
        arguments = {
            "desproxy": ["example.com", "80", "127.0.0.1", str(proxy.port), str(self.port)],
            "desproxy-socksserver": ["127.0.0.1", str(proxy.port), str(self.port)],
            "desproxy-dns": ["9.9.9.9", "127.0.0.1", str(proxy.port)],
            "socket2socket": ["127.0.0.1", str(proxy.port), str(self.port)],
        }[program]
        command = [os.path.join(SRC, program)] + arguments
        if descriptors:
            command = ["sh", "-c", 'ulimit -n "$0" && exec "$@"', str(descriptors)] + command
        self.terminal, terminal = pty.openpty()
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=terminal,
                                        stderr=terminal, env=environment(b"user:pass"))
        os.close(terminal)
        ready = threading.Event()
        self.reader = threading.Thread(target=self.read, args=(ready,), daemon=True)
        self.reader.start()
        if not ready.wait(TIMEOUT) or b"to Quit" not in self.output:
            self.stop()
            raise AssertionError(f"{program} did not start: {self.output.decode()}")

    def __enter__(self):
        return self

    def __exit__(self, *error):
        returncode = self.stop()
        if error[0] is None:
            check_exit(self.program, returncode, self.output)
            if returncode is not None:
                raise AssertionError(f"{self.program} exited: {self.output.decode()}")

    def stop(self):
        returncode = self.process.poll()
        self.process.kill()
        self.process.wait()
        self.reader.join(TIMEOUT)
        os.close(self.terminal)
        return returncode

    def read(self, ready):
        try:
            while True:
                data = os.read(self.terminal, 65536)
                if not data:
                    break
                self.output += data
                if b"to Quit" in self.output:
                    ready.set()
        except OSError:
            pass
        ready.set()

    def open_files(self):
        return len(os.listdir(f"/proc/{self.process.pid}/fd"))

    def works(self, timeout=TIMEOUT):
        with connect(self.port, timeout) as client:
            if self.program == "desproxy-socksserver":
                if socks5(client, b"\x05\x01\x00\x01" + ADDRESS)[1:2] != b"\x00":
                    return False
            return echoes(client)


def echoes(client):
    try:
        client.sendall(b"hello")
    except (BrokenPipeError, ConnectionResetError):
        return False
    return receive(client, 10) == b"echo:hello"


def socks5(client, request):
    client.sendall(b"\x05\x01\x00")
    receive(client, 2)
    client.sendall(request)
    return receive(client, 10)


def inetd(proxy, host="example.com", credentials=b"user:pass"):
    process = subprocess.Popen(
        [os.path.join(SRC, "desproxy-inetd"), host, "80", "127.0.0.1", str(proxy.port)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        bufsize=0, env=environment(credentials))
    output = b""
    try:
        try:
            process.stdin.write(b"hello")
        except BrokenPipeError:
            pass
        while b"echo:hello" not in output:
            if not select.select([process.stdout], [], [], TIMEOUT)[0]:
                raise AssertionError("desproxy-inetd hangs")
            data = process.stdout.read(65536)
            if not data:
                break
            output += data
        process.stdin.close()
        output += process.stdout.read()
        process.wait(TIMEOUT)
    finally:
        process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()
    check_exit("desproxy-inetd", process.returncode, output)
    return b"echo:hello" in output


class TunnelTest(unittest.TestCase):
    def test_servers(self):
        for program in SERVERS:
            with self.subTest(program), Server(program, Proxy()) as server:
                self.assertTrue(server.works())

    def test_socket2socket(self):
        with Server("socket2socket", Proxy()) as server, connect(server.port) as client:
            client.sendall(b"CONNECT a:1 HTTP/1.1\r\n\r\n")
            self.assertEqual(receive(client, len(OK)), OK)

    def test_inetd(self):
        self.assertTrue(inetd(Proxy()))

    def test_request_too_long(self):
        self.assertFalse(inetd(Proxy(), host="h" * 9000))


class LoginTest(unittest.TestCase):
    def test_credentials(self):
        cases = {
            "normal": b"user:pass",
            "spaces": b"user: my pass",
            "colon in password": b"user:pa:ss",
            "no password": b"user",
            "non-ASCII": "pe\u00f1a:contrase\u00f1a".encode(),
            "long password": b"user:" + b"p" * 245,
            "too long": b"user:" + b"p" * 300,
            "long, no colon": b"u" * 300,
        }
        for scheme in ("basic", "digest"):
            for name, credentials in cases.items():
                with self.subTest(scheme=scheme, credentials=name):
                    self.assertTrue(inetd(Proxy(scheme, credentials), credentials=credentials))

    def test_wrong_password(self):
        for scheme in ("basic", "digest"):
            with self.subTest(scheme):
                self.assertFalse(inetd(Proxy(scheme), credentials=b"user:wrong"))

    def test_nonce(self):
        for length in (0, 1, 31, 32, 33, 34, 44, 500):
            with self.subTest(length=length):
                self.assertEqual(inetd(Proxy("digest", nonce=b"n" * length)), length > 0)

    def test_long_realm_and_host(self):
        self.assertTrue(inetd(Proxy("digest", realm=b"r" * 1200), host="h" * 240))

    def test_challenge_layout(self):
        cases = {
            "large page": {"page": b"x" * 100000},
            "small pieces": {"piece": 25},
            "many headers": {"before": b"X-Header: some value\r\n" * 150},
            "connection header first": {"before": b"Connection: close\r\n"},
            "other scheme first": {"before": b"Proxy-Authenticate: Negotiate\r\n"},
            "connection kept open": {"hold": True},
        }
        for scheme in ("basic", "digest"):
            for name, options in cases.items():
                with self.subTest(scheme=scheme, layout=name):
                    self.assertTrue(inetd(Proxy(scheme, **options)))


class RefusalTest(unittest.TestCase):
    FORBIDDEN = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 5\r\n\r\nSorry"
    REPLIES = {
        "hangs up": (b"", False),
        "not HTTP": (b"SSH-2.0-x\r\n", True),
        "hangs up in the headers": (b"HTTP/1.1 200 OK\r\nX: 1", False),
        "no status code": (b"HTTP\r\n\r\n", True),
        "long header": (b"HTTP/1.1 200 OK\r\nX: " + b"x" * 3000 + b"\r\n\r\n", True),
        "forbidden": (FORBIDDEN, False),
        "forbidden, kept open": (FORBIDDEN, True),
        "unknown login, kept open":
            (b"HTTP/1.1 407 Login\r\nProxy-Authenticate: Negotiate\r\n\r\n", True),
    }

    def test_next_client_is_served(self):
        for program in SERVERS:
            for name, (reply, hold) in self.REPLIES.items():
                proxy = Proxy(reply=reply, hold=hold)
                with self.subTest(program, reply=name), Server(program, proxy) as server:
                    self.assertFalse(server.works())
                    proxy.reply = None
                    self.assertTrue(server.works())
                    proxy.reply = reply
                    self.assertFalse(server.works())
                    proxy.reply = None
                    self.assertTrue(server.works())

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc")
    def test_sockets_are_closed(self):
        cases = {
            "login": (Proxy("digest"), True),
            "wrong password": (Proxy("digest", b"user:other"), False),
            "forbidden": (Proxy(reply=self.FORBIDDEN), False),
        }
        for program in SERVERS:
            for name, (proxy, works) in cases.items():
                with self.subTest(program, case=name), Server(program, proxy) as server:
                    before = server.open_files()
                    for _ in range(10):
                        self.assertEqual(server.works(), works)
                    time.sleep(0.1)
                    self.assertLessEqual(server.open_files(), before + 1)


class CapacityTest(unittest.TestCase):
    def test_out_of_descriptors(self):
        for program in SERVERS:
            with self.subTest(program), Server(program, Proxy(), descriptors=24) as server:
                clients = [connect(server.port) for _ in range(30)]
                time.sleep(0.3)
                for client in clients:
                    client.close()
                self.assertTrue(server.works(timeout=10))
                self.assertLess(len(server.output), 100000)


class SocksTest(unittest.TestCase):
    HANDSHAKES = {
        "socks4": [(b"\x04\x01\x00\x50\x0a\x00\x00\x09user\x00", 8)],
        "socks5 address": [(b"\x05\x02\x00\x01", 2), (b"\x05\x01\x00\x01" + ADDRESS, 10)],
        "socks5 host": [(b"\x05\x01\x00", 2), (b"\x05\x01\x00\x03\x04host\x00\x50", 10)],
    }

    def setUp(self):
        self.proxy = Proxy()

    def start(self):
        return Server("desproxy-socksserver", self.proxy)

    def test_byte_by_byte(self):
        for name, messages in self.HANDSHAKES.items():
            with self.subTest(name), self.start() as server, connect(server.port) as client:
                for message, size in messages:
                    for byte in message:
                        client.sendall(bytes([byte]))
                        time.sleep(0.005)
                    self.assertEqual(len(receive(client, size)), size)
                self.assertTrue(echoes(client))

    def test_disconnect_during_handshake(self):
        for name, messages in self.HANDSHAKES.items():
            with self.subTest(name), self.start() as server:
                self.proxy.requests.clear()
                total = sum(len(message) for message, _ in messages)
                for length in range(total):
                    self.disconnect_after(length, messages, server.port)
                    self.assertTrue(server.works())
                self.assertEqual(len(self.proxy.requests), total)

    def disconnect_after(self, length, messages, port):
        with connect(port) as client:
            for message, size in messages:
                client.sendall(message[:length])
                length -= len(message)
                if length <= 0:
                    break
                receive(client, size)

    def test_stalled_client(self):
        with self.start() as server, connect(server.port) as stalled:
            stalled.sendall(b"\x04\x01\x00\x50\x0a")
            time.sleep(0.1)
            self.assertTrue(server.works(timeout=15))

    def test_destinations(self):
        cases = {
            b"\x01\x0a\x00\x00\x03\x00\x50": b"10.0.0.3:80",
            b"\x01\x03\x03\x03\x03\xff\xff": b"3.3.3.3:65535",
            b"\x03\x01a\x01\xbb": b"a:443",
            b"\x03\xff" + b"h" * 255 + b"\x01\xbb": b"h" * 255 + b":443",
        }
        with self.start() as server:
            for address, destination in cases.items():
                with self.subTest(destination=destination), connect(server.port) as client:
                    self.assertEqual(socks5(client, b"\x05\x01\x00" + address)[1:2], b"\x00")
                    self.assertEqual(self.proxy.requests[-1].split()[1], destination)

    def test_replies(self):
        cases = {
            "success": (b"\x05\x01\x00\x01" + ADDRESS, None, 0, 1),
            "refused": (b"\x05\x01\x00\x01" + ADDRESS, RefusalTest.FORBIDDEN, 4, 1),
            "bind": (b"\x05\x02\x00\x01" + ADDRESS, None, 7, 0),
            "IPv6": (b"\x05\x01\x00\x04" + bytes(18), None, 8, 0),
        }
        with self.start() as server:
            for name, (request, self.proxy.reply, code, requests) in cases.items():
                self.proxy.requests.clear()
                expected = struct.pack(">BBxB4xH", 5, code, 1, server.port)
                with self.subTest(name), connect(server.port) as client:
                    self.assertEqual(socks5(client, request), expected)
                    self.assertEqual(len(self.proxy.requests), requests)


@unittest.skipUnless(ISOLATED, "port 53 needs a private network (unshare -rn)")
class DnsTest(unittest.TestCase):
    QUERY = b"\x12\x34query"

    def setUp(self):
        self.proxy = DnsProxy()
        self.addCleanup(Server("desproxy-dns", self.proxy).__exit__, None)

    def udp(self, query):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(TIMEOUT)
            client.sendto(query, ("127.0.0.1", 53))
            return client.recv(65536)

    def send(self, client, *queries):
        client.sendall(b"".join(struct.pack(">H", len(query)) + query for query in queries))

    def answer(self, client):
        size = receive(client, 2)
        return receive(client, struct.unpack(">H", size)[0]) if size else None

    def test_tcp(self):
        for size in (20, 2000, 65535):
            self.proxy.size = size
            with self.subTest(size=size), connect(53) as client:
                self.send(client, self.QUERY)
                self.assertEqual(self.answer(client), self.proxy.answer(self.QUERY))

    def test_udp(self):
        for size in (20, 2000):
            self.proxy.size = size
            with self.subTest(size=size):
                self.assertEqual(self.udp(self.QUERY), self.proxy.answer(self.QUERY))

    def test_empty_udp_packet(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.sendto(b"", ("127.0.0.1", 53))
        self.assertEqual(self.udp(self.QUERY), self.proxy.answer(self.QUERY))

    def test_several_queries(self):
        queries = [b"\x00%dquery" % number for number in range(3)]
        with self.subTest("one after another"), connect(53) as client:
            for query in queries:
                self.send(client, query)
                self.assertEqual(self.answer(client), self.proxy.answer(query))
        with self.subTest("together"), connect(53) as client:
            self.send(client, *queries)
            for query in queries:
                self.assertEqual(self.answer(client), self.proxy.answer(query))

    def test_query_size(self):
        for size, answered in ((512, True), (513, False), (1400, False)):
            with self.subTest(size=size), connect(53) as client:
                self.send(client, b"q" * size)
                self.assertEqual(self.answer(client) is not None, answered)

    def test_idle_client_does_not_affect_others(self):
        with connect(53) as client:
            self.send(client, self.QUERY)
            self.answer(client)
        time.sleep(0.1)
        idle = connect(53)
        time.sleep(0.1)
        with connect(53) as client:
            time.sleep(0.1)
            idle.close()
            time.sleep(0.1)
            self.send(client, self.QUERY)
            self.assertEqual(self.answer(client), self.proxy.answer(self.QUERY))

    def test_client_resets_connection(self):
        query = struct.pack(">H", len(self.QUERY)) + self.QUERY
        for length in (0, 1, 5, len(query)):
            with self.subTest(length=length):
                with connect(53) as client:
                    client.sendall(query[:length])
                    if length == len(query):
                        self.answer(client)
                    time.sleep(0.1)
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.assertEqual(self.udp(self.QUERY), self.proxy.answer(self.QUERY))

    def test_proxy_hangs_up(self):
        self.udp(self.QUERY)
        self.proxy.reply = b""
        with connect(53) as client:
            self.send(client, self.QUERY)
            self.assertIsNone(self.answer(client))
        self.proxy.reply = None
        self.assertEqual(self.udp(self.QUERY), self.proxy.answer(self.QUERY))


def isolate():
    disable_time_wait = "echo 0 > /proc/sys/net/ipv4/tcp_max_tw_buckets"
    try:
        possible = subprocess.run(["unshare", "-rn", "sh", "-c", disable_time_wait],
                                  stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        return
    if possible.returncode == 0:
        os.execvp("unshare", ["unshare", "-rn", "sh", "-c", disable_time_wait + ' && exec "$@"',
                              "sh", sys.executable] + sys.argv + ["--isolated"])


def enable_loopback():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        fcntl.ioctl(sock, 0x8914, struct.pack("16sH14x", b"lo", 1))


if __name__ == "__main__":
    if ISOLATED:
        sys.argv.remove("--isolated")
        enable_loopback()
    else:
        isolate()
    unittest.main()
