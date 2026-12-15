# Gabbro

Gabbro is an HTTP/1.1 server library for Cave on the
[Basalt](https://github.com/cl0vek/basalt) runtime. One thread and one event loop serve every
connection: a slow client, a long download or a request that is answered a
minute later holds up nobody else. It is written entirely in Cave; Basalt is
its only dependency.

It has four parts, usable together or apart:

| Part | What you get |
| --- | --- |
| Parser | An incremental, sans-I/O parser for requests and responses: bytes in, a parsed message out, no sockets. Strict about message framing: anything ambiguous is refused |
| Writer | Status lines, headers that cannot be injected into, automatic `Content-Length` or chunked framing, the rules for `HEAD`, 204 and 304 |
| Router | `GET /users/:id/files/*path` to an integer route id, with 404 and 405 told apart |
| Server | Connections on Basalt: keep-alive, pipelining, `Expect: 100-continue`, timeouts, limits, streaming with backpressure, graceful shutdown, static files |

Cave has no closures or function pointers, so there are no handler
callbacks. The program owns the loop: it asks the server for the next thing
to do and gets a connection id with a complete request on it.

```cave
use basalt::Runtime
use gabbro::Server

fn run(server: &mut Server, rt: &mut Runtime) {
    while true {
        match gabbro::next(server, rt) {
            Request(conn) => {
                let ok = gabbro::respond_text(server, rt, conn, 200, "hello\n")
            }
            Done => { break }
            _ => { }
        }
    }
}
```

## Using it

Gabbro needs Basalt beside it. In a `quarry.manifest`, give both:

```text
entry:src/main.cave
dep:gabbro=../gabbro/src
dep:basalt=../basalt/src
```

and build with `quarry build`, or pass the same to the compiler:

```sh
cave build src/main.cave --dep gabbro=../gabbro/src --dep basalt=../basalt/src -o server
```

Linux only, as Basalt is.

## A first server

A complete program: it listens on a port the system picks, prints it, and
answers every request.

```cave
use basalt::Runtime
use gabbro::Server

fn serve(rt: &mut Runtime) -> i32 {
    var server = gabbro::new_server(gabbro::default_config())
    var port = 0
    match gabbro::listen_loopback(&mut server, rt, 0) {
        Ok(listener) => { port = basalt::listener_port(rt, listener) }
        Err(e) => { return 1 }
    }
    var banner: bytes = seq_new()
    std::append_str(&mut banner, "listening on 127.0.0.1:")
    std::append_i64_decimal(&mut banner, port as i64)
    push(banner, '\n')
    let w = fs::write_all(1, &banner)

    while true {
        match gabbro::next(&mut server, rt) {
            Request(conn) => {
                var text: bytes = seq_new()
                std::append_str(&mut text, "you asked for ")
                gabbro::path(&server, conn, &mut text)
                push(text, '\n')
                let ok = gabbro::respond_bytes(&mut server, rt, conn, 200, "text/plain; charset=utf-8", &text)
            }
            Done => { break }
            _ => { }
        }
    }
    return 0
}

fn main() -> i32 {
    match basalt::new_runtime() {
        Ok(r) => {
            var rt = r
            let code = serve(&mut rt)
            basalt::shutdown(&mut rt)
            return code
        }
        Err(e) => { return 1 }
    }
}
```

`gabbro::next` takes the place of `basalt::next`. It accepts connections,
reads and parses requests, enforces timeouts and limits, and answers
malformed requests itself. It returns a `Step`:

| Step | Meaning |
| --- | --- |
| `Request(conn)` | A complete request, head and body, is ready on `conn`. Answer it now or later |
| `Drained(conn)` | The output of a response being streamed has all been sent: write more |
| `Closed(conn)` | The connection is gone, whatever closed it. Delivered once per connection |
| `Stopped` | `drain` was called and the last connection has closed |
| `Done` | The runtime has nothing left to wait for |
| `Other(event)` | A Basalt event that is not the server's (the program's own timers, wakes, streams) |

A connection id is an `i64` that is never reused. Every function that takes
one is safe to call with an id whose connection has closed: readers append
nothing, `respond` returns `false`. So a program that answers later needs no
bookkeeping to find out whether the client is still there. `gabbro::slot(conn)`
gives a small index, reused after a close, for per-connection state kept in
a sequence.

## Reading the request

The request stays readable from `Request(conn)` until the next call of
`next` after it was answered.

```cave
use basalt::Runtime
use gabbro::Server

fn describe(server: &mut Server, rt: &mut Runtime, conn: i64) {
    var out: bytes = seq_new()
    gabbro::method(server, conn, &mut out)          // GET
    push(out, ' ')
    gabbro::path(server, conn, &mut out)            // /search, still percent-encoded
    push(out, ' ')
    var term: bytes = seq_new()
    if gabbro::query_param(server, conn, "q", &mut term) {
        std::append_bytes(&mut out, &term)          // decoded: "two words" for ?q=two+words
    }
    var agent: bytes = seq_new()
    if gabbro::header(server, conn, "user-agent", &mut agent) {
        push(out, ' ')
        std::append_bytes(&mut out, &agent)
    }
    if gabbro::method_is(server, conn, "POST") {
        gabbro::body(server, conn, &mut out)        // decoded from chunked if it was
    }
    push(out, '\n')
    let ok = gabbro::respond_bytes(server, rt, conn, 200, "text/plain; charset=utf-8", &out)
}
```

Header names are matched without regard to case; several lines with one
name are joined with `, `. `gabbro::host` gives the host the request is for
(the authority of an absolute-form target wins over `Host`, RFC 9112 3.2.2).
A request body is always delivered whole and decoded: Gabbro buffers it, up
to `Config.limits.max_body`.

## Answering

`respond_text`, `respond_html`, `respond_json` and `respond_bytes` send a
status and a body. `respond_error` sends a one-line page for a status, and
`respond_redirect` a `Location`. For other headers build a `Response`:

```cave
use basalt::Runtime
use gabbro::Server

fn answer(server: &mut Server, rt: &mut Runtime, conn: i64) {
    var r = gabbro::response(201)
    let a = gabbro::add_header_str(&mut r, "Content-Type", "application/json")
    let b = gabbro::add_header_str(&mut r, "Location", "/items/17")
    let c = gabbro::add_header_str(&mut r, "Cache-Control", "no-store")
    var body: bytes = seq_new()
    std::append_str(&mut body, "{\"id\":17}\n")
    let ok = gabbro::respond(server, rt, conn, &r, &body)
}
```

The writer adds `Content-Length`, and `Connection` where one is needed.
`add_header` refuses those names and `Transfer-Encoding`, refuses a name
that is not a token, and refuses a value holding CR, LF, NUL or another
control byte, so data from a request cannot inject a header or split a
response. A `HEAD` request gets the same head and no body; statuses 204 and
304 get no body and no framing headers.

Cave has no wall clock, so Gabbro cannot write a `Date` header by itself.
Give it one with `set_date`; `format_http_date` turns seconds since 1970
into the right form:

```cave
use gabbro::Server

fn stamp(server: &mut Server, unix_seconds: i64) {
    var date: bytes = seq_new()
    if gabbro::format_http_date(unix_seconds, &mut date) {
        let ok = gabbro::set_date(server, &date)    // "Mon, 14 Dec 2026 10:00:00 GMT"
    }
}
```

### Streaming a body

When the body is large or its length is not known, send it in pieces.
`begin_response` sends the head, `write_chunk` a piece, `end_response` the
end. With a negative length an HTTP/1.1 client gets `Transfer-Encoding:
chunked`; an HTTP/1.0 client gets a body that ends when the connection
closes.

Nothing blocks: what the socket does not take is queued. So a program
sending much more than a client reads must watch `pending` and wait for
`Step::Drained`, or the queue grows without bound:

```cave
use basalt::Runtime
use gabbro::Server

struct Download {
    conn: i64,
    left: i32,
}

fn start(server: &mut Server, rt: &mut Runtime, conn: i64, d: &mut Download) {
    let r = gabbro::response(200)
    if gabbro::begin_response(server, rt, conn, &r, -1) {
        d.conn = conn
        d.left = 100000000
        pour(server, rt, d)
    }
}

// Call again on Step::Drained(d.conn).
fn pour(server: &mut Server, rt: &mut Runtime, d: &mut Download) {
    var piece: bytes = seq_new()
    for i in 0..65536 {
        push(piece, 'x')
    }
    while d.left > 0 && gabbro::pending(server, rt, d.conn) < 262144 {
        var n = len(piece)
        if n > d.left {
            n = d.left
        }
        if !gabbro::write_chunk(server, rt, d.conn, piece[0:n]) {
            d.left = 0          // the client left
            return
        }
        d.left = d.left - n
    }
    if d.left == 0 {
        let done = gabbro::end_response(server, rt, d.conn)
    }
}
```

## Routing

A `Router` maps a method and a path to a route id: the number `add_route`
returned, 0 for the first route, then 1, 2 and so on.

```cave
use basalt::Runtime
use gabbro::Server
use gabbro::Router

fn routes() -> Router {
    var router = gabbro::router_new(false)
    let r0 = gabbro::add_route(&mut router, "GET /")
    let r1 = gabbro::add_route(&mut router, "GET /users/:id")
    let r2 = gabbro::add_route(&mut router, "PUT /users/:id")
    let r3 = gabbro::add_route(&mut router, "GET /users/:id/files/*path")
    return router
}

fn handle(server: &mut Server, rt: &mut Runtime, router: &Router, conn: i64) {
    var params = gabbro::params_new()
    var id = -1
    match gabbro::route(server, conn, router, &mut params) {
        Found(route) => { id = route }
        MethodNotAllowed => { }
        NotFound => { }
    }
    if id == 0 {
        let ok = gabbro::respond_text(server, rt, conn, 200, "front page\n")
    } else if id == 1 || id == 2 {
        var text: bytes = seq_new()
        std::append_str(&mut text, "user ")
        let found = gabbro::param(&params, "id", &mut text)
        push(text, '\n')
        let ok = gabbro::respond_bytes(server, rt, conn, 200, "text/plain; charset=utf-8", &text)
    } else if id == 3 {
        var file: bytes = seq_new()
        let found = gabbro::param(&params, "path", &mut file)     // "a/b.txt", decoded
        let ok = gabbro::respond_bytes(server, rt, conn, 200, "text/plain; charset=utf-8", &file)
    } else {
        // 404, or 405 with "Allow: GET, PUT, HEAD" for DELETE /users/7.
        let ok = gabbro::respond_no_route(server, rt, conn, router)
    }
}
```

- `:name` matches one non-empty segment; `*name`, in last place, matches
  the rest of the path. Both are captured percent-decoded.
- Where several routes match, a literal segment wins over a parameter and a
  parameter over a wildcard, segment by segment from the left, whatever the
  order of registration. `/users/me` beats `/users/:id`.
- A `GET` route also answers `HEAD`. The method `*` matches every method.
- `router_new(true)` ignores one trailing slash, in routes and in requests;
  `router_new(false)` treats `/a` and `/a/` as different paths.
- `.` and `..` segments are not interpreted: they are ordinary segments.

The router does not need the server: `route_match` takes a method and a
path as bytes.

## Answering later

A request does not have to be answered inside the `Request` step. Keep the
connection id, return to the loop, and call `respond` when the answer is
ready. Other connections are served in the meantime. Here each request is
answered one second after it arrived, by a Basalt timer whose token is the
connection id:

```cave
use basalt::Runtime
use basalt::Event
use gabbro::Server

fn run(server: &mut Server, rt: &mut Runtime) {
    while true {
        match gabbro::next(server, rt) {
            Request(conn) => {
                let timer = basalt::sleep(rt, 1000, conn)
            }
            Other(event) => {
                match event {
                    Timer(timer, conn) => {
                        // `false` if the client left meanwhile: nothing to undo.
                        let ok = gabbro::respond_text(server, rt, conn, 200, "done\n")
                    }
                    _ => { }
                }
            }
            Done => { break }
            _ => { }
        }
    }
}
```

On a keep-alive connection the next pipelined request is delivered only
after the current one is answered, so responses always leave in the order
of the requests.

## Timeouts and limits

All of them are fields of `Config`; start from `default_config()`.

| Field | Default | Effect |
| --- | --- | --- |
| `header_timeout_ms` | 10000 | Time for a request head, from accept or from the first byte of a later request. A client that dribbles its head (slowloris) gets 408 and is closed at this time however often it sends a byte. A connection that never sent anything is closed without a response |
| `request_timeout_ms` | 60000 | Time for a whole request, head and body: 408 |
| `idle_timeout_ms` | 60000 | Time a kept-alive connection may wait for its next request: closed quietly |
| `write_timeout_ms` | 30000 | Time queued output may sit without the client taking a byte: dropped. Checked by a timer that is rarely re-armed, so the drop can come up to one more timeout late |
| `linger_ms` | 1000 | After a final response, how long to wait for the client to close first |
| `max_connections` | 0 (none) | More connections than this wait in the kernel's backlog until one closes |
| `max_requests` | 0 (none) | Requests served on one connection; the last response carries `Connection: close` |
| `backlog` | 1024 | The listen backlog |
| `limits.max_line` | 8192 | Bytes in the request line (414) or in one header line (431) |
| `limits.max_headers` | 100 | Header and trailer fields (431) |
| `limits.max_head` | 32768 | Bytes of the whole head (431) |
| `limits.max_trailer` | 8192 | Bytes of the trailer section of a chunked body (431) |
| `limits.max_body` | 1048576 | Bytes of a request body (413). A `Content-Length` over it is refused before any of the body is read |

A timeout of 0 or less is switched off.

```cave
use gabbro::Server

fn strict_server() -> Server {
    var config = gabbro::default_config()
    config.header_timeout_ms = 2000
    config.max_connections = 10000
    config.limits.max_body = 65536
    return gabbro::new_server(config)
}
```

`linger_ms` and `max_connections` are handed to Basalt by `listen`, and
Basalt applies them to every stream of the runtime, not only the server's.

## Stopping gracefully

`drain(server, rt, grace_ms)` stops listening and closes the connections
that are between requests. A request being received or answered completes,
its response carries `Connection: close`, and its connection closes. After
`grace_ms` the connections still open are dropped. Then `next` returns
`Step::Stopped`.

```cave
use basalt::Runtime
use gabbro::Server

fn run_until_quit(server: &mut Server, rt: &mut Runtime) {
    while true {
        match gabbro::next(server, rt) {
            Request(conn) => {
                var p: bytes = seq_new()
                gabbro::path(server, conn, &mut p)
                let ok = gabbro::respond_text(server, rt, conn, 200, "ok\n")
                if std::bytes_eq_str(&p, "/quit") {
                    gabbro::drain(server, rt, 5000)
                }
            }
            Stopped => { break }
            Done => { break }
            _ => { }
        }
    }
}
```

## Static files

`serve_file` answers the request on a connection with a file from a
directory and returns the status it sent:

```cave
use basalt::Runtime
use gabbro::Server

fn serve_static(server: &mut Server, rt: &mut Runtime, conn: i64, root: &bytes) {
    var raw: bytes = seq_new()
    gabbro::path(server, conn, &mut raw)
    var relative: bytes = seq_new()
    if gabbro::percent_decode(&raw, &mut relative) {
        let status = gabbro::serve_file(server, rt, conn, root, &relative)
    } else {
        let ok = gabbro::respond_error(server, rt, conn, 400)
    }
}
```

- The path cannot leave the root: a `..` segment is 403, a NUL byte is 400,
  and the file's real path, with symbolic links resolved by `fs::realpath`,
  must be inside the root's real path (403 otherwise). Links that stay
  inside the root are followed.
- A path ending in `/` serves `index.html` in that directory. There are no
  directory listings.
- `Content-Type` comes from the file extension (`content_type`);
  unknown extensions are `application/octet-stream`.
- `GET` and `HEAD` only (405 otherwise). A single byte range
  (`Range: bytes=0-99`, `bytes=100-`, `bytes=-50`) gets 206, or 416 when it
  starts past the end; a request for several ranges, or with `If-Range`,
  gets the whole file.
- The file is read 64 KiB at a time as the client takes it, and reading
  stops while 256 KiB are queued: serving a 32 MiB file to a slow reader
  was measured to add under 1 MiB to the server's memory.
- No `Last-Modified`, `ETag` or conditional requests: Cave cannot read a
  file's modification time.
- Reading a file blocks the loop for the time of each read, as all file
  I/O does in Cave.

## The parser on its own

The parser does no I/O. Give it bytes as they come, in pieces of any size;
the result does not depend on where the pieces are cut.

```cave
use gabbro::Message

// Returns the number of complete requests in `input`.
fn count_requests(input: &bytes) -> i32 {
    var m = gabbro::request_parser(gabbro::default_limits())
    var count = 0
    var pos = 0
    while pos < len(input) {
        pos = pos + gabbro::feed(&mut m, input[pos:len(input)])
        match gabbro::phase(&m) {
            Complete => {
                // Read it: msg_method, msg_path, msg_header, m.body ...
                count = count + 1
                gabbro::reset(&mut m)       // the next pipelined request
            }
            Failed(error) => {
                // gabbro::error_status(error) is the status to answer with.
                return count
            }
            _ => { }                        // Head or Body: more bytes needed
        }
    }
    return count
}
```

`response_parser` reads responses with the same machinery, for a client or
a proxy. It needs to know when the request was a `HEAD`, and `finish`
tells it the connection closed, which is how a response without
`Content-Length` or chunked framing ends:

```cave
use gabbro::Message

fn status_of(reply: &bytes, was_head: bool) -> i32 {
    var m = gabbro::response_parser(gabbro::default_limits(), was_head)
    let used = gabbro::feed(&mut m, reply)
    gabbro::finish(&mut m)
    match gabbro::phase(&m) {
        Complete => { return gabbro::msg_status(&m) }
        _ => { return -1 }
    }
}
```

### What the parser refuses

Request smuggling works where two parsers read one message differently, so
this one accepts a single reading of the framing and refuses the rest. The
section numbers are from RFC 9112 unless RFC 9110 is named.

| Input | Result |
| --- | --- |
| A line ended by a bare LF, anywhere in the head, chunk sizes and trailers (2.2 lets a recipient accept it; Gabbro does not) | 400 |
| A request line that is not `method SP target SP HTTP/d.d` with single spaces (3) | 400 |
| A major version other than 1 (2.3). `HTTP/1.2` and later minors are read as HTTP/1.1 | 505 |
| A target with a space, a control byte, a byte over 0x7E or a malformed `%` escape; `*` without `OPTIONS`; authority form without `CONNECT` (3.2) | 400 |
| Whitespace between a header name and the colon (5.1) | 400 |
| A continuation line (obs-fold) in a request (5.2). In a response it is unfolded to spaces | 400 |
| NUL, CR or another control byte than HTAB in a header value (RFC 9110 5.5) | 400 |
| HTTP/1.1 without `Host`, or with two, or with a malformed one (3.2) | 400 |
| `Content-Length` that is not 1 to 18 digits, including `+5`, `0x5` and `5, 5` (6.3) | 400 |
| More than one `Content-Length` line, even with equal values (6.3 lets a recipient merge them; Gabbro does not) | 400 |
| `Content-Length` together with `Transfer-Encoding` (6.1, 6.3) | 400 |
| `Transfer-Encoding` where `chunked` is not last, or is repeated, such as `xchunked`, `chunked, gzip`, `identity` (6.3) | 400 |
| `Transfer-Encoding` with another coding before a final `chunked`, such as `gzip, chunked` (6.1) | 501 |
| `Transfer-Encoding` in an HTTP/1.0 request (6.1) | 400 |
| A chunk size that is not 1 to 15 hex digits, or has whitespace before or after it, even before a `;` (7.1 allows whitespace there; Gabbro does not) | 400 |
| Chunk data not followed by CRLF (7.1) | 400 |
| An `Expect` other than `100-continue` in an HTTP/1.1 request (RFC 9110 10.1.1) | 417 |
| A request line over `max_line` | 414 |
| A header line, the header count, the head or the trailers over their limits | 431 |
| A body over `max_body` | 413 |

Accepted and normalised: empty lines before a request line are skipped
(2.2); chunk extensions are ignored; trailer fields are kept apart from the
headers (`msg_trailer`) and never merged into them; header names are
case-insensitive and values lose their surrounding spaces and tabs.

## Writing responses without the server

The writer also works on plain bytes, for use with the parser alone:

```cave
use gabbro::Message

fn reply(request: &Message, out: &mut bytes) -> bool {
    var r = gabbro::response(200)
    let a = gabbro::add_header_str(&mut r, "Content-Type", "text/plain")
    var body: bytes = seq_new()
    std::append_str(&mut body, "hello\n")
    // Returns whether the connection stays open afterwards.
    return gabbro::encode_response(out, &r, gabbro::reply_to(request), &body)
}
```

`encode_head`, `encode_chunk` and `encode_last_chunk` do the same for a
body sent in pieces.

## Function reference

Every function that fills `out` appends to it. None of them traps on any
input.

### Parser

| Function | Purpose |
| --- | --- |
| `default_limits() -> Limits` | Lines of 8192 bytes, 100 fields, head 32768, trailers 8192, body 1 MiB |
| `request_parser(limits) -> Message` | A parser for one request |
| `response_parser(limits, head_request) -> Message` | A parser for one response |
| `feed(m, input) -> i32` | Give bytes; returns how many were consumed |
| `finish(m)` | The input ended: completes a close-delimited response, fails an unfinished message with `Truncated` |
| `phase(m) -> Phase` | `Head`, `Body`, `Complete` or `Failed(error)` |
| `reset(m)` | Start on the next message |
| `set_head_request(m, head_request)` | For a response parser, whether the next response answers a `HEAD` |
| `msg_started(m) -> bool` | Whether any byte of the current message was consumed |
| `msg_method(m, out)`, `msg_method_is(m, name) -> bool` | The request method |
| `msg_target(m, out)`, `msg_form(m) -> TargetForm` | The request target as sent, and its form |
| `msg_path(m, out)`, `msg_query(m, out)` | The path and the query of the target, percent-encoded |
| `msg_host(m, out) -> bool` | The host the request is for |
| `msg_minor(m) -> i32` | The minor HTTP version, 0 or 1 |
| `msg_status(m) -> i32`, `msg_reason(m, out)` | The status and reason phrase of a response |
| `msg_header(m, name, out) -> bool` | A header's value, repeated lines joined with `, ` |
| `msg_header_count(m) -> i32`, `msg_header_name(m, index, out) -> bool`, `msg_header_value(m, index, out) -> bool` | The header lines one by one, in order |
| `msg_trailer(m, name, out) -> bool` | A trailer field of a chunked message |
| `msg_content_length(m) -> i64` | The `Content-Length`, or -1 |
| `msg_is_chunked(m) -> bool` | Whether the body is chunked |
| `msg_keep_alive(m) -> bool` | Whether the connection can carry another message |
| `msg_expects_continue(m) -> bool` | Whether the request has `Expect: 100-continue` |
| `msg_body(m, out)` | The decoded body so far (also the field `m.body`) |
| `error_status(error) -> i32` | The status to answer a `ParseError` with |
| `error_text(error) -> str` | A short description of a `ParseError` |
| `percent_decode(input, out) -> bool` | Decode `%XX`; `false` for a malformed escape |
| `query_pair(query, index, name, value) -> bool` | Pair number `index` of a query string or form body, decoded |
| `query_get(query, name, out) -> bool` | The first value called `name` |

### Writer

| Function | Purpose |
| --- | --- |
| `response(status) -> Response` | A response with no headers |
| `response_status(r) -> i32` | Its status |
| `add_header(r, name, value) -> bool`, `add_header_str(r, name, value) -> bool` | Add a header line; `false` if it is not safe to send |
| `set_close(r)` | Close the connection after this response |
| `reply_to(request) -> ReplyTo` | What a response must know about its request |
| `encode_head(out, r, to, length) -> bool` | A response head; negative `length` means chunked |
| `encode_response(out, r, to, body) -> bool` | A complete response |
| `encode_chunk(out, data)`, `encode_last_chunk(out)` | Pieces of a chunked body |
| `reason_phrase(status) -> str` | `"Not Found"` for 404; empty for an unregistered code |
| `format_http_date(unix_seconds, out) -> bool` | `Sun, 06 Nov 1994 08:49:37 GMT` |

### Router

| Function | Purpose |
| --- | --- |
| `router_new(lenient_slash) -> Router` | An empty router |
| `add_route(router, spec) -> i32` | Register `"METHOD /pattern"`; the route id, or -1 |
| `route_match(router, method, path, params) -> Routed` | `Found(id)`, `MethodNotAllowed` or `NotFound` |
| `allowed_methods(router, path, out)` | The `Allow` value for a path |
| `params_new() -> Params` | An empty set of captures |
| `param(params, name, out) -> bool` | A captured value, decoded |
| `param_count(params) -> i32` | How many were captured |

### Server

| Function | Purpose |
| --- | --- |
| `default_config() -> Config` | The defaults in the table above |
| `new_server(config) -> Server` | A server that is not listening yet |
| `listen(server, rt, address, port) -> Result<i64, Error>` | Listen on an IPv4 address; the Basalt listener handle |
| `listen_loopback(server, rt, port) -> Result<i64, Error>` | Listen on 127.0.0.1 |
| `next(server, rt) -> Step` | Wait for the next thing to do |
| `drain(server, rt, grace_ms)` | Stop gracefully |
| `is_draining(server) -> bool` | Whether `drain` was called |
| `set_date(server, value) -> bool` | The `Date` header to send, or empty for none |
| `server_stats(server) -> ServerStats` | Counters: accepted, requests, rejected, timed out, open |
| `connection_count(server) -> i32` | Connections open now |
| `slot(conn) -> i32` | A small reusable index for a connection id |
| `is_pending(server, conn) -> bool` | Whether `conn` has an unanswered request |
| `method(server, conn, out)`, `method_is(server, conn, name) -> bool` | The request method |
| `target(server, conn, out)`, `path(server, conn, out)`, `query(server, conn, out)` | The target and its parts, percent-encoded |
| `query_param(server, conn, name, out) -> bool` | A query parameter, decoded |
| `header(server, conn, name, out) -> bool`, `host(server, conn, out) -> bool` | Request headers |
| `body(server, conn, out)`, `body_len(server, conn) -> i32` | The request body |
| `request_number(server, conn) -> i32` | 1 for the first request on the connection |
| `route(server, conn, router, params) -> Routed` | `route_match` for the request |
| `respond(server, rt, conn, r, body) -> bool` | Answer with a `Response` and a body |
| `respond_bytes(server, rt, conn, status, content_type, body) -> bool` | Answer with a body of a given type |
| `respond_text`, `respond_html`, `respond_json` `(server, rt, conn, status, body) -> bool` | The same for three common types |
| `respond_redirect(server, rt, conn, status, location) -> bool` | Answer with a `Location` |
| `respond_error(server, rt, conn, status) -> bool` | Answer with a one-line page such as `404 Not Found` |
| `respond_no_route(server, rt, conn, router) -> bool` | 404, or 405 with `Allow` |
| `begin_response(server, rt, conn, r, length) -> bool` | Start a response sent in pieces |
| `write_chunk(server, rt, conn, data) -> bool` | Send a piece |
| `end_response(server, rt, conn) -> bool` | Finish it |
| `pending(server, rt, conn) -> i32` | Output bytes queued and not yet sent |
| `abort(server, rt, conn) -> bool` | Drop the connection without a response |
| `access_log(server, conn, host, time, out) -> bool` | A Common Log Format line for the request just answered |
| `content_type(file_name) -> str` | A media type by file extension |
| `serve_file(server, rt, conn, root, relative) -> i32` | Answer with a file; returns the status sent |

## Errors

Nothing in Gabbro traps on input, from the network or from the program.

- A malformed request never reaches the program. The server answers it with
  the status in the table above and `Connection: close`, counts it in
  `ServerStats.rejected`, and closes the connection. With the parser alone,
  `phase` returns `Failed(error)`; `error_status` and `error_text` describe
  it.
- A client that goes away is reported once, as `Step::Closed(conn)`.
  Functions given its id afterwards do nothing and say so: `respond`,
  `begin_response`, `write_chunk`, `end_response` and `abort` return
  `false`, readers append nothing, `pending` and `body_len` return 0.
- `respond` and `begin_response` also return `false` for a second answer to
  one request and for a status below 200.
- `listen` returns Basalt's `Err` when the address cannot be bound.
- `add_header`, `add_route`, `set_date` and `respond_redirect` return
  `false` or -1 for arguments they will not accept, and change nothing.

## Examples

Three programs under `examples/`, each built with
`quarry build --manifest examples/NAME/quarry.manifest`:

| Example | What it shows |
| --- | --- |
| `hello` | A router, a path parameter, a JSON reply, an echo of the request body, counters, graceful stop on `GET /quit` |
| `delayed` | `GET /wait/:ms` answered after a Basalt timer: many slow requests in flight on one thread |
| `files` | A static file server for a directory, with an access log on standard output |

## Tests

```sh
cave test tests/gabbro_test.cave --dep gabbro=src --dep basalt=../basalt/src
```

runs 376 tests from the quarry's directory (the static-file tests read
`tests/www`). About 300 work on bytes: the parser, where every message is
parsed whole, split at every byte boundary and one byte at a time and must
give the same result, the writer and the router. The rest run a Gabbro
server and its clients in one Basalt runtime over loopback: keep-alive,
pipelining, timeouts, limits, streaming with backpressure, shutdown and
static files.

```sh
CAVE=cave QUARRY=quarry python3 tests/examples_test.py
```

builds the three examples and drives them with real sockets and, when it is
installed, with curl: keep-alive, pipelining, a chunked upload, refused
requests, a slowloris client, 1000 connections open at once, the connection
cap, a 32 MiB download by a slow reader, and graceful shutdown.

## Performance

One measurement, to give an order of magnitude and no more. `hello` built
with `--release`, loaded over loopback by eight Python processes holding 64
keep-alive connections in all, on a 32-core Linux machine that was busy
with other work: about 84,000 requests per second for `GET /`, with the
server using about three quarters of one core. Basalt's own `http-hello`
example, which does not parse requests beyond finding the blank line, did
about 102,000 under the same load. With requests pipelined 16 deep the
figures were about 115,000 and 146,000.

## Limits

- HTTP/1.0 and HTTP/1.1 over plain TCP. No TLS, no HTTP/2, no WebSocket or
  other `Upgrade`, no `CONNECT` tunnels (a `CONNECT` request is parsed and
  handed to the program like any other).
- IPv4 only, as Basalt's listeners are.
- A request body is buffered whole before the program sees the request, and
  is limited by `max_body` (at most 2147418112 bytes). There is no way to
  read an upload as it arrives.
- No content codings: Gabbro does not compress or decompress. Request
  transfer codings other than `chunked` are refused with 501.
- No `multipart/form-data` or cookie parsing; `query_pair` reads
  urlencoded forms.
- The server sends no `Date` header unless the program supplies one, and
  cannot time-stamp its access log, because Cave has no wall clock. Basalt
  does not report a peer's address, so the access log's host is the
  caller's too.
- `linger_ms` and `max_connections` apply to the whole Basalt runtime.
- Static files have no conditional requests and no multi-range responses.
- One thread. Work the program does between two calls of `next` delays
  every connection.
- Struct fields are public in Cave. Treat the fields of `Message` (other
  than `body`), `Response`, `Router`, `Params` and `Server` as private.

## License

MIT or Apache-2.0, at your option.
