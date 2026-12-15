#!/usr/bin/env python3
"""End-to-end checks of Gabbro's example servers over real sockets.

    CAVE=/path/to/cave QUARRY=/path/to/quarry python3 tests/examples_test.py

Builds each example with Quarry, starts it, and talks HTTP to it over
loopback, with raw sockets and with curl (the curl checks are skipped when
curl is not installed). Exits 0 when every check passes. Needs Python 3.8 or
later, and a limit of at least 1100 open files for the 1000-connection check.
"""

import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAVE = os.environ.get("CAVE", "cave")
QUARRY = os.environ.get("QUARRY", "quarry")
CURL = shutil.which("curl")
FAILURES = []
STARTED = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok or not detail else ": " + str(detail)[:300]))
    sys.stdout.flush()
    if not ok:
        FAILURES.append(name)


def build(example):
    manifest = os.path.join(ROOT, "examples", example, "quarry.manifest")
    done = subprocess.run(
        [QUARRY, "build", "--compiler", CAVE, "--manifest", manifest],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if done.returncode != 0:
        print(done.stdout)
        raise SystemExit("could not build " + example)
    return os.path.join(ROOT, "examples", example, "quarry-out")


def start(exe, *arguments):
    """Start a server example and return (process, port)."""
    proc = subprocess.Popen([exe] + [str(a) for a in arguments], stdout=subprocess.PIPE, text=True)
    STARTED.append(proc)
    banner = proc.stdout.readline()
    port = int(banner.strip().rsplit(":", 1)[1])
    return proc, port


def stop(proc):
    proc.kill()
    return proc.communicate()[0]


def connect(port, timeout=10):
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.settimeout(timeout)
    return s


def read_to_end(sock):
    data = b""
    while True:
        try:
            chunk = sock.recv(65536)
        except ConnectionResetError:
            return data
        if not chunk:
            return data
        data += chunk


class Reader:
    """Reads HTTP responses from a socket, keeping what is left over."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = b""

    def fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError("connection closed")
        self.buf += chunk

    def line(self):
        while b"\r\n" not in self.buf:
            self.fill()
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def exactly(self, n):
        while len(self.buf) < n:
            self.fill()
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def response(self, head=False):
        """Return (status, headers with lower-case names, body)."""
        status = int(self.line().split(b" ")[1])
        headers = {}
        while True:
            line = self.line()
            if not line:
                break
            name, value = line.split(b":", 1)
            headers[name.decode().lower()] = value.strip().decode()
        if head or status in (204, 304) or status < 200:
            return status, headers, b""
        if headers.get("transfer-encoding") == "chunked":
            body = b""
            while True:
                size = int(self.line().split(b";")[0], 16)
                if size == 0:
                    while self.line():
                        pass
                    return status, headers, body
                body += self.exactly(size)
                self.exactly(2)
        return status, headers, self.exactly(int(headers["content-length"]))


def get(port, target, extra=""):
    s = connect(port)
    s.sendall(("GET " + target + " HTTP/1.1\r\nHost: test\r\n" + extra + "\r\n").encode())
    result = Reader(s).response()
    s.close()
    return result


def curl(*arguments, data=None):
    done = subprocess.run([CURL, "-sS", "--max-time", "30"] + list(arguments),
                          input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return done.returncode, done.stdout, done.stderr


def finish(proc, timeout=10):
    try:
        out = proc.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        return None, proc.communicate()[0]
    return proc.returncode, out


def resident_kb(proc):
    with open("/proc/%d/status" % proc.pid) as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    return 0


def test_hello_basics(exe):
    proc, port = start(exe)
    s = connect(port)
    s.sendall(b"GET / HTTP/1.1\r\nHost: test\r\n\r\n")
    want = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
            b"Content-Length: 18\r\n\r\nhello from gabbro\n")
    r = Reader(s)
    check("hello: GET / answers these exact bytes", r.exactly(len(want)) == want)

    # Keep-alive: 200 more requests on the same connection.
    good = 0
    for i in range(200):
        s.sendall(b"GET /hello/%d HTTP/1.1\r\nHost: test\r\n\r\n" % i)
        status, headers, body = r.response()
        good += status == 200 and body == b"hello, %d\n" % i and "connection" not in headers
    check("hello: keep-alive serves 200 requests on one connection", good == 200, good)

    # Pipelining: 100 requests in one write, answers in order.
    s.sendall(b"".join(b"GET /hello/p%d HTTP/1.1\r\nHost: test\r\n\r\n" % i for i in range(100)))
    bodies = [r.response()[2] for i in range(100)]
    check("hello: 100 pipelined requests are answered in order",
          bodies == [b"hello, p%d\n" % i for i in range(100)])

    # A pipelined mix, split in the middle of a request.
    mix = (b"POST /echo HTTP/1.1\r\nHost: test\r\nContent-Length: 5\r\n\r\nfirst"
           b"GET /users/7?fields=a%20b HTTP/1.1\r\nHost: test\r\n\r\n"
           b"POST /echo HTTP/1.1\r\nHost: test\r\nTransfer-Encoding: chunked\r\n\r\n"
           b"3\r\nthi\r\n2\r\nrd\r\n0\r\n\r\n")
    s.sendall(mix[:70])
    time.sleep(0.05)
    s.sendall(mix[70:])
    got = [r.response() for i in range(3)]
    check("hello: pipelined POST, GET, chunked POST",
          [g[2] for g in got] == [b"first", b'{"id":"7","fields":"a b"}\n', b"third"], got)
    check("hello: JSON reply has its content type", got[1][1].get("content-type") == "application/json")
    s.close()

    status, headers, body = get(port, "/hello/w%C3%B6rld%21")
    check("hello: path parameter is percent-decoded", body == "hello, wörld!\n".encode(), body)

    # A chunked upload sent slowly, with chunk extensions and a trailer.
    payload = bytes((i * 31) % 256 for i in range(300000))
    s = connect(port)
    s.sendall(b"POST /echo HTTP/1.1\r\nHost: test\r\nTransfer-Encoding: chunked\r\nTrailer: X-Sum\r\n\r\n")
    position = 0
    size = 1
    while position < len(payload):
        piece = payload[position:position + size]
        frame = b"%x;note=\"a;b\"\r\n" % len(piece) + piece + b"\r\n"
        middle = len(frame) // 2
        s.sendall(frame[:middle])
        if size < 64:
            time.sleep(0.002)
        s.sendall(frame[middle:])
        position += len(piece)
        size = min(size * 3, 40000)
    s.sendall(b"0\r\nX-Sum: 1\r\n\r\n")
    status, headers, body = Reader(s).response()
    check("hello: chunked upload of 300000 bytes is echoed intact",
          status == 200 and body == payload, (status, len(body)))
    s.close()

    s = connect(port)
    big = b"x" * (1 << 20)
    s.sendall(b"POST /echo HTTP/1.1\r\nHost: test\r\nContent-Length: %d\r\n\r\n" % len(big) + big)
    status, headers, body = Reader(s).response()
    check("hello: a 1 MiB body (the limit) is accepted", status == 200 and body == big, status)
    s.close()

    s = connect(port)
    s.sendall(b"POST /echo HTTP/1.1\r\nHost: test\r\nContent-Length: 1048577\r\n\r\n")
    r = Reader(s)
    status, headers, body = r.response()
    check("hello: a larger body gets 413 and the connection closes",
          status == 413 and headers.get("connection") == "close" and read_to_end(s) == b"", status)
    s.close()

    status, headers, body = get(port, "/nope")
    check("hello: unknown path gets 404", status == 404, status)
    s = connect(port)
    s.sendall(b"DELETE /echo HTTP/1.1\r\nHost: test\r\n\r\n")
    status, headers, body = Reader(s).response()
    check("hello: wrong method gets 405 with Allow", status == 405 and headers.get("allow") == "POST", headers)
    s.close()
    status, headers, body = get(port, "/hello/x/")
    check("hello: trailing slash is accepted by this router", status == 200 and body == b"hello, x\n", status)

    # Requests a careful server refuses, each on its own connection.
    refusals = [
        ("Content-Length with Transfer-Encoding (CL.TE)",
         b"POST /echo HTTP/1.1\r\nHost: t\r\nContent-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n"
         b"0\r\n\r\nGET /quit HTTP/1.1\r\nHost: t\r\n\r\n", 400),
        ("two different Content-Length headers",
         b"POST /echo HTTP/1.1\r\nHost: t\r\nContent-Length: 4\r\nContent-Length: 40\r\n\r\nabcd", 400),
        ("Transfer-Encoding: xchunked",
         b"POST /echo HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: xchunked\r\n\r\n0\r\n\r\n", 400),
        ("Transfer-Encoding: gzip, chunked",
         b"POST /echo HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: gzip, chunked\r\n\r\n0\r\n\r\n", 501),
        ("a folded header line",
         b"GET / HTTP/1.1\r\nHost: t\r\nX-A: 1\r\n Transfer-Encoding: chunked\r\n\r\n", 400),
        ("bare LF line endings", b"GET / HTTP/1.1\nHost: t\n\n", 400),
        ("whitespace before the colon",
         b"POST /echo HTTP/1.1\r\nHost: t\r\nTransfer-Encoding : chunked\r\n\r\n0\r\n\r\n", 400),
        ("a missing Host header", b"GET / HTTP/1.1\r\n\r\n", 400),
        ("HTTP/2.0 in the request line", b"GET / HTTP/2.0\r\nHost: t\r\n\r\n", 505),
        ("a 9000-byte header line", b"GET / HTTP/1.1\r\nHost: t\r\nX: " + b"a" * 9000 + b"\r\n\r\n", 431),
        ("a 9000-byte target", b"GET /" + b"a" * 9000 + b" HTTP/1.1\r\nHost: t\r\n\r\n", 414),
        ("a bad chunk size",
         b"POST /echo HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n-1\r\nabc\r\n0\r\n\r\n", 400),
    ]
    for name, request, want in refusals:
        s = connect(port)
        s.sendall(request)
        data = read_to_end(s)
        s.close()
        first = data.split(b"\r\n", 1)[0]
        check("hello: refuses %s with %d and closes" % (name, want),
              first.startswith(b"HTTP/1.1 %d " % want) and data.count(b"HTTP/1.1 ") == 1, first)
    status, headers, body = get(port, "/stats")
    # The twelve above and the 413 before them.
    check("hello: still serving after the refusals", status == 200 and b'"rejected":13' in body, body)

    s = connect(port)
    s.sendall(b"POST /echo HTTP/1.1\r\nHost: t\r\nContent-Length: 3\r\nExpect: 100-continue\r\n\r\n")
    r = Reader(s)
    interim = r.response()[0]
    s.sendall(b"abc")
    status, headers, body = r.response()
    check("hello: Expect: 100-continue gets 100, then the answer",
          interim == 100 and status == 200 and body == b"abc", (interim, status))
    s.close()

    s = connect(port)
    s.sendall(b"GET / HTTP/1.0\r\n\r\n")
    data = read_to_end(s)
    check("hello: HTTP/1.0 request is answered and closed",
          data.endswith(b"Connection: close\r\n\r\nhello from gabbro\n"), data)
    s.close()

    if CURL:
        base = "http://127.0.0.1:%d" % port
        code, out, err = curl(base + "/")
        check("curl: GET /", code == 0 and out == b"hello from gabbro\n", err)
        code, out, err = curl("-i", base + "/users/42?fields=name")
        check("curl: GET with a query, JSON back",
              code == 0 and out.endswith(b'{"id":"42","fields":"name"}\n') and b"application/json" in out, out)
        code, out, err = curl("-I", base + "/")
        check("curl: HEAD has the headers and no body",
              code == 0 and b"Content-Length: 18" in out and not out.endswith(b"gabbro\n"), err)
        code, out, err = curl("--data-binary", "@-", base + "/echo", data=payload)
        check("curl: POST with Content-Length", code == 0 and out == payload, err)
        code, out, err = curl("-H", "Transfer-Encoding: chunked", "--data-binary", "@-", base + "/echo", data=payload)
        check("curl: POST chunked", code == 0 and out == payload, err)
        code, out, err = curl("-v", "-H", "Expect: 100-continue", "--data-binary", "@-", base + "/echo", data=b"wait")
        check("curl: Expect: 100-continue", code == 0 and out == b"wait" and b"100 Continue" in err, err)
        code, out, err = curl("--http1.0", base + "/hello/old")
        check("curl: HTTP/1.0", code == 0 and out == b"hello, old\n", err)
        code, out, err = curl("-w", "%{num_connects}\n", base + "/", base + "/hello/again")
        check("curl: reuses the connection for a second request",
              code == 0 and out == b"hello from gabbro\n1\nhello, again\n0\n", out)
        code, out, err = curl("-o", "/dev/null", "-w", "%{http_code}", "-X", "PUT", base + "/echo")
        check("curl: 405 for the wrong method", out == b"405", out)
    else:
        print("skip curl checks: curl is not installed")
    stop(proc)


def test_hello_slowloris(exe):
    proc, port = start(exe, 0, 500)
    slow = connect(port)
    silent = connect(port)
    began = time.time()
    slow.sendall(b"GET / HTTP/1.1\r\nHost: t\r\nX-Slow: ")
    slow.settimeout(0.1)
    data = b""
    sent_while_waiting = 0
    quick_ok = True
    while time.time() - began < 5:
        try:
            slow.sendall(b"a")
            sent_while_waiting += 1
        except OSError:
            break
        # Other clients are served while the slow one dribbles.
        quick_ok = quick_ok and get(port, "/")[0] == 200
        try:
            chunk = slow.recv(65536)
        except socket.timeout:
            continue
        except ConnectionResetError:
            break
        if not chunk:
            break
        data += chunk
    took = time.time() - began
    check("slowloris: a head trickled a byte at a time gets 408",
          data.startswith(b"HTTP/1.1 408 ") and b"Connection: close" in data, data)
    check("slowloris: cut off after the 500 ms header timeout, not later",
          0.45 <= took < 1.5, "%.2f s" % took)
    check("slowloris: other clients were served meanwhile", quick_ok and sent_while_waiting >= 2)
    silent.settimeout(3)
    check("slowloris: a connection that sends nothing is closed without a response",
          read_to_end(silent) == b"")
    slow.close()
    silent.close()
    stop(proc)


def test_hello_many_connections(exe):
    proc, port = start(exe)
    socks = []
    began = time.time()
    for i in range(1000):
        socks.append(connect(port, 30))
    for i, s in enumerate(socks):
        s.sendall(b"GET /hello/%d HTTP/1.1\r\nHost: t\r\n\r\n" % i)
    good = 0
    for i, s in enumerate(socks):
        status, headers, body = Reader(s).response()
        good += status == 200 and body == b"hello, %d\n" % i
    check("1000 connections open at once are all answered", good == 1000, good)
    status, headers, body = get(port, "/stats")
    check("1000 connections: the server counts them open", b'"open":1001' in body, body)
    # A second round on the same connections, in reverse order.
    for i, s in reversed(list(enumerate(socks))):
        s.sendall(b"GET /hello/again%d HTTP/1.1\r\nHost: t\r\n\r\n" % i)
    good = 0
    for i, s in enumerate(socks):
        good += Reader(s).response()[2] == b"hello, again%d\n" % i
    check("1000 connections: second request on each", good == 1000, good)
    took = time.time() - began
    for s in socks:
        s.close()
    deadline = time.time() + 5
    body = b""
    while time.time() < deadline:
        body = get(port, "/stats")[2]
        if b'"open":1}' in body:
            break
        time.sleep(0.05)
    check("1000 connections: all released after the clients close", b'"open":1}' in body, body)
    print("     (1000 connections, 2000 requests in %.2f s)" % took)
    stop(proc)


def test_hello_connection_cap(exe):
    proc, port = start(exe, 0, 10000, 4)
    socks = [connect(port) for i in range(7)]
    for s in socks:
        s.sendall(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
    time.sleep(0.3)
    answered = 0
    for s in socks:
        s.settimeout(0.05)
        try:
            answered += s.recv(65536).startswith(b"HTTP/1.1 200")
        except socket.timeout:
            pass
    check("connection cap: only 4 of 7 connections are served", answered == 4, answered)
    for s in socks[:4]:
        s.close()
    late = 0
    for s in socks[4:]:
        s.settimeout(5)
        try:
            late += s.recv(65536).startswith(b"HTTP/1.1 200")
        except socket.timeout:
            pass
        s.close()
    check("connection cap: the waiting ones are served when room is made", late == 3, late)
    stop(proc)


def test_hello_graceful_shutdown(exe):
    proc, port = start(exe)
    idle = connect(port)
    idle.sendall(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
    Reader(idle).response()
    busy = connect(port)
    busy.sendall(b"POST /echo HTTP/1.1\r\nHost: t\r\nContent-Length: 10\r\n\r\n01234")
    time.sleep(0.1)
    status, headers, body = get(port, "/quit")
    check("shutdown: /quit is answered", status == 200 and body == b"stopping\n")
    check("shutdown: the idle connection is closed", read_to_end(idle) == b"")
    time.sleep(0.1)
    refused = False
    try:
        connect(port).close()
    except OSError:
        refused = True
    check("shutdown: new connections are refused", refused)
    check("shutdown: the server waits for the request in flight", proc.poll() is None)
    busy.sendall(b"56789")
    status, headers, body = Reader(busy).response()
    check("shutdown: the request in flight is answered, with Connection: close",
          status == 200 and body == b"0123456789" and headers.get("connection") == "close", headers)
    check("shutdown: then its connection closes", read_to_end(busy) == b"")
    code, out = finish(proc)
    check("shutdown: the server exits 0", code == 0, code)
    check("shutdown: it reports what it served", out.strip() == "served 3 requests", out)

    # A client that never finishes is dropped at the deadline (2 s here).
    proc, port = start(exe)
    stuck = connect(port)
    stuck.sendall(b"POST /echo HTTP/1.1\r\nHost: t\r\nContent-Length: 10\r\n\r\n01234")
    time.sleep(0.1)
    began = time.time()
    get(port, "/quit")
    code, out = finish(proc)
    took = time.time() - began
    check("shutdown: a stuck client is dropped at the 2 s deadline", code == 0 and 1.8 <= took < 4, "%.2f s" % took)
    stuck.close()


def test_delayed(exe):
    proc, port = start(exe)
    began = time.time()
    socks = [connect(port, 30) for i in range(500)]
    for s in socks:
        s.sendall(b"GET /wait/700 HTTP/1.1\r\nHost: t\r\n\r\n")
    # A short wait asked later is answered first.
    first = time.time()
    status, headers, body = get(port, "/wait/50")
    short = time.time() - first
    check("delayed: a 50 ms request is answered while 500 others wait",
          status == 200 and body == b"waited 50 ms\n" and short < 0.5, "%.2f s" % short)
    good = 0
    for s in socks:
        status, headers, body = Reader(s).response()
        good += status == 200 and body == b"waited 700 ms\n"
    took = time.time() - began
    check("delayed: 500 requests of 700 ms each are all answered", good == 500, good)
    check("delayed: together they took about 700 ms, not 350 s", 0.65 <= took < 5, "%.2f s" % took)
    print("     (500 concurrent 700 ms requests answered in %.2f s)" % took)

    # Two requests on one connection are answered in order, each after its own delay.
    s = socks[0]
    began = time.time()
    s.sendall(b"GET /wait/300 HTTP/1.1\r\nHost: t\r\n\r\nGET /wait/100 HTTP/1.1\r\nHost: t\r\n\r\n")
    r = Reader(s)
    bodies = [r.response()[2], r.response()[2]]
    took = time.time() - began
    check("delayed: pipelined waits run one after the other",
          bodies == [b"waited 300 ms\n", b"waited 100 ms\n"] and 0.38 <= took < 2, "%.2f s" % took)
    for s in socks:
        s.close()

    # A client that leaves before its answer does not disturb the server.
    gone = connect(port)
    gone.sendall(b"GET /wait/200 HTTP/1.1\r\nHost: t\r\n\r\n")
    gone.close()
    time.sleep(0.4)
    check("delayed: still serving after a client left early", get(port, "/wait/1")[0] == 200)
    check("delayed: bad delay gets 400", get(port, "/wait/soon")[0] == 400)

    waiting = connect(port)
    waiting.sendall(b"GET /wait/600 HTTP/1.1\r\nHost: t\r\n\r\n")
    time.sleep(0.1)
    began = time.time()
    get(port, "/quit")
    status, headers, body = Reader(waiting).response()
    code, out = finish(proc)
    took = time.time() - began
    check("delayed: shutdown waits for the waiting request",
          status == 200 and headers.get("connection") == "close" and code == 0 and 0.4 <= took < 3,
          (status, code, "%.2f s" % took))


def test_files(exe):
    top = tempfile.mkdtemp(prefix="gabbro-files-")
    try:
        root = os.path.join(top, "root")
        os.makedirs(os.path.join(root, "docs"))
        with open(os.path.join(top, "secret.txt"), "wb") as f:
            f.write(b"not for serving\n")
        with open(os.path.join(root, "index.html"), "wb") as f:
            f.write(b"<h1>front page</h1>\n")
        with open(os.path.join(root, "docs", "a b.txt"), "wb") as f:
            f.write(b"a file with a space\n")
        with open(os.path.join(root, "style.css"), "wb") as f:
            f.write(b"body { margin: 0 }\n")
        with open(os.path.join(root, "empty.bin"), "wb") as f:
            pass
        os.symlink(os.path.join(top, "secret.txt"), os.path.join(root, "link.txt"))
        os.symlink("style.css", os.path.join(root, "inside.css"))
        big = b"".join(hashlib.sha256(b"%d" % i).digest() for i in range(1 << 20))  # 32 MiB
        with open(os.path.join(root, "big.bin"), "wb") as f:
            f.write(big)
        proc, port = start(exe, root)

        status, headers, body = get(port, "/")
        check("files: / serves index.html as text/html",
              status == 200 and body == b"<h1>front page</h1>\n" and headers["content-type"].startswith("text/html"), headers)
        status, headers, body = get(port, "/docs/a%20b.txt")
        check("files: percent-encoded name in a subdirectory", status == 200 and body == b"a file with a space\n", status)
        status, headers, body = get(port, "/style.css")
        check("files: Content-Type by extension", headers.get("content-type") == "text/css; charset=utf-8", headers)
        status, headers, body = get(port, "/empty.bin")
        check("files: empty file", status == 200 and body == b"" and headers.get("content-length") == "0", headers)
        check("files: missing file gets 404", get(port, "/missing.txt")[0] == 404)
        check("files: a directory without index.html gets 404", get(port, "/docs/")[0] == 404)
        for target in ("/../secret.txt", "/%2e%2e/secret.txt", "/docs/..%2f..%2fsecret.txt", "/docs/../../secret.txt"):
            status, headers, body = get(port, target)
            check("files: %s gets 403" % target, status == 403 and b"not for serving" not in body, status)
        status, headers, body = get(port, "/link.txt")
        check("files: a symbolic link out of the root gets 403", status == 403 and b"not for serving" not in body, status)
        status, headers, body = get(port, "/inside.css")
        check("files: a symbolic link inside the root is served", status == 200 and body == b"body { margin: 0 }\n", status)
        check("files: NUL in the path gets 400", get(port, "/index.html%00.txt")[0] == 400)
        s = connect(port)
        s.sendall(b"POST /index.html HTTP/1.1\r\nHost: t\r\nContent-Length: 0\r\n\r\n")
        status, headers, body = Reader(s).response()
        check("files: POST gets 405 with Allow", status == 405 and headers.get("allow") == "GET, HEAD", headers)
        s.close()

        status, headers, body = get(port, "/big.bin", "Range: bytes=1000000-1999999\r\n")
        check("files: a byte range of the large file",
              status == 206 and body == big[1000000:2000000]
              and headers.get("content-range") == "bytes 1000000-1999999/%d" % len(big), (status, headers))
        status, headers, body = get(port, "/big.bin", "Range: bytes=-5\r\n")
        check("files: a suffix range", status == 206 and body == big[-5:], status)
        status, headers, body = get(port, "/big.bin", "Range: bytes=%d-\r\n" % len(big))
        check("files: a range past the end gets 416",
              status == 416 and headers.get("content-range") == "bytes */%d" % len(big), headers)

        # A 32 MiB download by a slow reader, while other clients are served.
        before = resident_kb(proc)
        s = connect(port, 30)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        s.sendall(b"GET /big.bin HTTP/1.1\r\nHost: t\r\n\r\nGET /style.css HTTP/1.1\r\nHost: t\r\n\r\n")
        time.sleep(0.5)
        stalled = resident_kb(proc)
        r = Reader(s)
        status = int(r.line().split(b" ")[1])
        while r.line():
            pass
        digest = hashlib.sha256()
        received = len(r.buf)
        digest.update(r.buf)
        r.buf = b""
        peak = stalled
        others = 0
        rounds = 0
        while received < len(big):
            chunk = s.recv(min(262144, len(big) - received))
            if not chunk:
                break
            digest.update(chunk)
            received += len(chunk)
            rounds += 1
            if rounds % 16 == 0:
                time.sleep(0.01)
                peak = max(peak, resident_kb(proc))
            if rounds % 64 == 0:
                others += get(port, "/style.css")[0] == 200
        check("files: slow reader gets all 32 MiB intact",
              status == 200 and received == len(big) and digest.digest() == hashlib.sha256(big).digest(), received)
        check("files: other clients are served during the download", others >= 1, others)
        check("files: server memory stays far below the file size (%d kB before, %d kB at most)" % (before, peak),
              peak - before < 4096, peak - before)
        status, headers, body = r.response()
        check("files: the pipelined request after the download is answered", status == 200 and body == b"body { margin: 0 }\n")
        s.close()

        # A client that abandons a download does not hold the server up.
        s = connect(port)
        s.sendall(b"GET /big.bin HTTP/1.1\r\nHost: t\r\n\r\n")
        s.recv(1000)
        s.close()
        check("files: still serving after an abandoned download", get(port, "/style.css")[0] == 200)

        if CURL:
            base = "http://127.0.0.1:%d" % port
            target = os.path.join(top, "download.bin")
            code, out, err = curl("-o", target, base + "/big.bin")
            with open(target, "rb") as f:
                same = f.read() == big
            check("curl: downloads the 32 MiB file intact", code == 0 and same, err)
            code, out, err = curl("--limit-rate", "8M", "-o", target, base + "/big.bin")
            with open(target, "rb") as f:
                same = f.read() == big
            check("curl: the same at a limited rate of 8 MiB/s", code == 0 and same, err)
            code, out, err = curl("-r", "100-199", base + "/big.bin")
            check("curl: a byte range", code == 0 and out == big[100:200], err)
            code, out, err = curl("-I", base + "/big.bin")
            check("curl: HEAD reports the size", b"Content-Length: %d" % len(big) in out, out)
            code, out, err = curl("--path-as-is", "-o", "/dev/null", "-w", "%{http_code}", base + "/../secret.txt")
            check("curl: --path-as-is traversal gets 403", out == b"403", out)
        log = stop(proc)
        lines = log.splitlines()
        check("files: access log has a line per request",
              '- - - [-] "GET /style.css HTTP/1.1" 200 19' in lines
              and '- - - [-] "GET /missing.txt HTTP/1.1" 404 14' in lines
              and '- - - [-] "GET /big.bin HTTP/1.1" 206 1000000' in lines, lines[:6])
    finally:
        shutil.rmtree(top, ignore_errors=True)


def main():
    try:
        hello = build("hello")
        delayed = build("delayed")
        files = build("files")
        test_hello_basics(hello)
        test_hello_slowloris(hello)
        test_hello_many_connections(hello)
        test_hello_connection_cap(hello)
        test_hello_graceful_shutdown(hello)
        test_delayed(delayed)
        test_files(files)
    finally:
        for proc in STARTED:
            if proc.poll() is None:
                proc.kill()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
