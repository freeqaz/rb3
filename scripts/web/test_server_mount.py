#!/usr/bin/env python3
"""Tests for native/web/server.py's --mount pass-through.

Run: python3 scripts/web/test_server_mount.py
Starts a fake upstream and the real RB3Handler on loopback ports; no game
assets or web build needed.
"""
import http.client
import http.server
import os
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "native", "web"))
import server as rb3_server  # noqa: E402

BODY = bytes(range(256)) * 4096  # 1 MiB, so the body crosses several chunks


class Upstream(http.server.BaseHTTPRequestHandler):
    """Records what it was asked; answers like a small Range-capable server."""
    seen = []

    def log_message(self, *a):
        pass

    def _answer(self, head):
        Upstream.seen.append((self.command, self.path, dict(self.headers)))
        if self.headers.get("X-Real-IP") == "8.8.8.8":
            self.send_response(403)
            self.send_header("Content-Length", "9")
            self.end_headers()
            if not head:
                self.wfile.write(b"forbidden")
            return
        rng = self.headers.get("Range")
        if rng:
            a, b = rng.split("=")[1].split("-")
            a, b = int(a), int(b)
            part = BODY[a:b + 1]
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (a, b, len(BODY)))
        else:
            part = BODY
            self.send_response(200)
        self.send_header("Content-Type", "application/x-upstream")
        self.send_header("Content-Length", str(len(part)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        self.send_header("ETag", '"abc"')
        self.end_headers()
        if not head:
            self.wfile.write(part)

    def do_GET(self):
        self._answer(False)

    def do_HEAD(self):
        self._answer(True)


def serve(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class MountTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = serve(Upstream)
        cls.front = serve(rb3_server.RB3Handler)
        cls.port = cls.front.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.front.shutdown()
        cls.up.shutdown()

    def setUp(self):
        Upstream.seen.clear()
        rb3_server.MOUNTS[:] = [("/xenon/", "127.0.0.1", self.up.server_address[1])]

    def req(self, method, path, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request(method, path, headers=headers or {})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r, body

    def test_get_strips_the_prefix_and_keeps_the_query(self):
        r, body = self.req("GET", "/xenon/data/disc/a.ark?v=3")
        self.assertEqual(r.status, 200)
        self.assertEqual(body, BODY)
        self.assertEqual(Upstream.seen[0][:2], ("GET", "/data/disc/a.ark?v=3"))

    def test_range_passes_through_with_206(self):
        r, body = self.req("GET", "/xenon/a.ark", {"Range": "bytes=1000-70999"})
        self.assertEqual(r.status, 206)
        self.assertEqual(body, BODY[1000:71000])
        self.assertEqual(r.getheader("Content-Range"),
                         "bytes 1000-70999/%d" % len(BODY))

    def test_upstream_headers_are_not_doubled_or_replaced(self):
        r, _ = self.req("GET", "/xenon/release/x.wasm")
        # /release/ on this server means "immutable for a year"; a mounted
        # path must carry the mounted server's policy instead, exactly once.
        self.assertEqual(r.headers.get_all("Cache-Control"), ["no-store"])
        self.assertEqual(r.headers.get_all("Cross-Origin-Embedder-Policy"),
                         ["require-corp"])
        self.assertEqual(r.getheader("Content-Type"), "application/x-upstream")
        self.assertEqual(r.getheader("ETag"), '"abc"')

    def test_head_has_headers_and_no_body(self):
        r, body = self.req("HEAD", "/xenon/a.ark")
        self.assertEqual(r.status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(r.getheader("Content-Length"), str(len(BODY)))
        self.assertEqual(Upstream.seen[0][0], "HEAD")

    def test_loopback_peer_forwarded_address_is_believed(self):
        # The test client IS a loopback peer, i.e. it stands where nginx does.
        self.req("GET", "/xenon/", {"X-Real-IP": "100.101.2.3"})
        self.assertEqual(Upstream.seen[0][2]["X-Real-IP"], "100.101.2.3")
        self.assertEqual(Upstream.seen[0][2]["X-Forwarded-For"], "100.101.2.3")

    def test_upstream_refusal_reaches_the_client(self):
        r, body = self.req("GET", "/xenon/", {"X-Real-IP": "8.8.8.8"})
        self.assertEqual(r.status, 403)
        self.assertEqual(body, b"forbidden")

    def test_client_forwarded_for_alone_is_not_trusted_over_the_peer(self):
        # No X-Real-IP: the peer address goes upstream, and a client-supplied
        # X-Forwarded-For is replaced rather than passed along.
        self.req("GET", "/xenon/", {"X-Forwarded-For": "100.9.9.9"})
        self.assertEqual(Upstream.seen[0][2]["X-Real-IP"], "127.0.0.1")
        self.assertEqual(Upstream.seen[0][2]["X-Forwarded-For"], "127.0.0.1")

    def test_non_loopback_peer_cannot_name_its_own_address(self):
        # Stand-in for a LAN client hitting this 0.0.0.0-bound port directly:
        # with no trusted peers, a supplied X-Real-IP must be ignored.
        saved = set(rb3_server._LOCALHOST_ADDRS)
        rb3_server._LOCALHOST_ADDRS.clear()
        try:
            self.req("GET", "/xenon/", {"X-Real-IP": "100.101.2.3"})
        finally:
            rb3_server._LOCALHOST_ADDRS.update(saved)
        self.assertEqual(Upstream.seen[0][2]["X-Real-IP"], "127.0.0.1")
        self.assertEqual(Upstream.seen[0][2]["X-Forwarded-For"], "127.0.0.1")

    def test_only_listed_request_headers_are_forwarded(self):
        self.req("GET", "/xenon/", {"Cookie": "a=b", "Authorization": "x",
                                    "If-None-Match": '"abc"'})
        h = Upstream.seen[0][2]
        self.assertNotIn("Cookie", h)
        self.assertNotIn("Authorization", h)
        self.assertEqual(h["If-None-Match"], '"abc"')

    def test_bare_prefix_redirects_relatively(self):
        r, _ = self.req("GET", "/xenon")
        self.assertEqual(r.status, 301)
        self.assertEqual(r.getheader("Location"), "xenon/")
        self.assertEqual(Upstream.seen, [])

    def test_dead_upstream_is_a_502(self):
        dead = serve(Upstream)
        port = dead.server_address[1]
        dead.shutdown()
        dead.server_close()
        rb3_server.MOUNTS[:] = [("/xenon/", "127.0.0.1", port)]
        r, body = self.req("GET", "/xenon/")
        self.assertEqual(r.status, 502)
        self.assertIn(b"not answering", body)

    def test_other_paths_do_not_reach_the_mount(self):
        for path in ("/xenonx/a", "/index.html", "/api/version"):
            self.req("GET", path)
        self.assertEqual(Upstream.seen, [])

    def test_no_mounts_means_no_pass_through(self):
        rb3_server.MOUNTS[:] = []
        r, _ = self.req("GET", "/xenon/a.ark")
        self.assertEqual(r.status, 404)
        self.assertEqual(Upstream.seen, [])

    def test_parse_mount(self):
        self.assertEqual(rb3_server.parse_mount("/xenon=http://127.0.0.1:8424"),
                         ("/xenon/", "127.0.0.1", 8424))
        self.assertEqual(rb3_server.parse_mount("xenon/=http://localhost:8424/"),
                         ("/xenon/", "127.0.0.1", 8424))
        for bad in ("/xenon", "/=http://127.0.0.1:1", "/a/b=http://127.0.0.1:1",
                    "/api=http://127.0.0.1:1", "/x=http://192.168.8.2:80",
                    "/x=https://127.0.0.1:1", "/x=http://127.0.0.1",
                    "/x=http://127.0.0.1:1/sub"):
            with self.assertRaises(SystemExit, msg=bad):
                rb3_server.parse_mount(bad)


if __name__ == "__main__":
    unittest.main(verbosity=1)
