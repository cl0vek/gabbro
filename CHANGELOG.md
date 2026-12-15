# Changelog

## 0.1.0

First release.

- Incremental sans-I/O parser for HTTP/1.0 and HTTP/1.1 requests and
  responses: all four request-target forms, header rules of RFC 9110 and
  RFC 9112, `Content-Length` and chunked bodies with trailers, strict
  refusal of ambiguous framing, size limits, `Expect: 100-continue`,
  keep-alive and pipelining.
- Percent-decoding and query-string helpers.
- Response writer: reason phrases, injection-proof headers, automatic
  `Content-Length` or chunked framing, `HEAD`, 204 and 304 rules, HTTP
  dates.
- Router with literal, `:param` and `*wildcard` segments, 404 and 405 with
  `Allow`, and an optional lenient trailing slash.
- Server on Basalt: keep-alive and pipelined connections, header, request,
  idle and write timeouts, connection and request caps, streamed responses
  with backpressure, graceful shutdown, an access-log line, and static
  files with byte ranges.
- Examples `hello`, `delayed` and `files`; 376 tests and an end-to-end
  script.
