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

    def do_POST(self):
        Upstream.seen.append((self.command, self.path, dict(self.headers)))
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Other(http.server.BaseHTTPRequestHandler):
    """A second upstream, to tell which mount a request reached."""
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Other.seen.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "5")
        self.end_headers()
        self.wfile.write(b"other")

    def do_POST(self):
        Other.seen.append("POST " + self.path)
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()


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
        Other.seen.clear()
        rb3_server.MOUNTS[:] = [("/xenon/", "127.0.0.1", self.up.server_address[1], None)]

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
        rb3_server.MOUNTS[:] = [("/xenon/", "127.0.0.1", port, None)]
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

    def root_and_named(self):
        """A root mount plus a named one on a second upstream."""
        other = serve(Other)
        self.addCleanup(other.shutdown)
        rb3_server.MOUNTS[:] = [("/", "127.0.0.1", self.up.server_address[1], None),
                                ("/wii/", "127.0.0.1", other.server_address[1], None)]

    def test_root_mount_takes_every_path_unchanged(self):
        rb3_server.MOUNTS[:] = [("/", "127.0.0.1", self.up.server_address[1], None)]
        for path in ("/", "/index.html", "/api/version", "/data/disc/a.ark?v=1"):
            Upstream.seen.clear()
            r, body = self.req("GET", path)
            self.assertEqual(r.status, 200, path)
            self.assertEqual(body, BODY, path)
            self.assertEqual(Upstream.seen[0][1], path)

    def test_longer_prefix_wins_over_the_root_mount(self):
        self.root_and_named()
        r, body = self.req("GET", "/wii/release/x.js?v=2")
        self.assertEqual(body, b"other")
        self.assertEqual(Other.seen, ["/release/x.js?v=2"])
        self.assertEqual(Upstream.seen, [])
        r, body = self.req("GET", "/wiiz/x")  # not under /wii/: the root mount's
        self.assertEqual(body, BODY)
        self.assertEqual(Upstream.seen[0][1], "/wiiz/x")

    def test_bare_named_prefix_still_redirects_beside_a_root_mount(self):
        self.root_and_named()
        r, _ = self.req("GET", "/wii")
        self.assertEqual(r.status, 301)
        self.assertEqual(r.getheader("Location"), "wii/")
        self.assertEqual(Upstream.seen, [])

    def test_post_under_a_mount_is_dropped_with_204(self):
        self.root_and_named()
        for path in ("/wii/api/telemetry/abc", "/api/telemetry/abc", "/anything"):
            r, body = self.req("POST", path, {"Content-Length": "0"})
            self.assertEqual((r.status, body), (204, b""), path)
        self.assertEqual(Upstream.seen, [])
        self.assertEqual(Other.seen, [])

    def public_site(self):
        """The deployed shape: by public Host, the root is another build and
        /wii/ is this server through itself; any Host, /xenon/ is the other."""
        up = self.up.server_address[1]
        rb3_server.MOUNTS[:] = [("/xenon/", "127.0.0.1", up, None),
                                ("/", "127.0.0.1", up, "home.example"),
                                ("/wii/", "127.0.0.1", self.port, "home.example")]

    def test_host_scoped_root_mount_only_applies_to_that_host(self):
        self.public_site()
        r, body = self.req("GET", "/api/version", {"Host": "home.example"})
        self.assertEqual(body, BODY)
        self.assertEqual(Upstream.seen[0][1], "/api/version")
        Upstream.seen.clear()
        for host in ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port,
                     "other.example", "home.example.evil"):
            r, body = self.req("GET", "/api/version", {"Host": host})
            self.assertEqual(r.status, 200, host)
            self.assertIn(b'"version"', body, host)  # this server's own answer
        self.assertEqual(Upstream.seen, [])

    def test_host_match_ignores_case_and_port(self):
        self.public_site()
        for host in ("HOME.Example", "home.example:443"):
            Upstream.seen.clear()
            self.req("GET", "/x", {"Host": host})
            self.assertEqual([s[1] for s in Upstream.seen], ["/x"], host)

    def test_public_wii_prefix_reaches_this_server_through_itself(self):
        self.public_site()
        r, body = self.req("GET", "/wii/api/version", {"Host": "home.example",
                                                       "X-Real-IP": "100.64.0.9"})
        self.assertEqual(r.status, 200)
        self.assertIn(b'"version"', body)
        self.assertEqual(Upstream.seen, [])  # not the root mount's server

    def test_unscoped_mount_applies_on_every_host(self):
        self.public_site()
        for host in ("home.example", "127.0.0.1:%d" % self.port):
            Upstream.seen.clear()
            self.req("GET", "/xenon/a", {"Host": host})
            self.assertEqual([s[1] for s in Upstream.seen], ["/a"], host)

    def test_post_is_dropped_only_where_a_mount_applies(self):
        self.public_site()
        r, _ = self.req("POST", "/wii/api/telemetry/abc",
                        {"Host": "home.example", "Content-Length": "0"})
        self.assertEqual(r.status, 204)
        r, _ = self.req("POST", "/api/nope", {"Content-Length": "0"})
        self.assertEqual(r.status, 404)  # local Host: no root mount, this server's 404

    def test_post_outside_any_mount_is_still_this_servers(self):
        r, _ = self.req("POST", "/api/nope", {"Content-Length": "0"})
        self.assertEqual(r.status, 404)

    def test_parse_mount(self):
        self.assertEqual(rb3_server.parse_mount("/xenon=http://127.0.0.1:8424"),
                         ("/xenon/", "127.0.0.1", 8424, None))
        self.assertEqual(rb3_server.parse_mount("xenon/=http://localhost:8424/"),
                         ("/xenon/", "127.0.0.1", 8424, None))
        self.assertEqual(rb3_server.parse_mount("Home.Example/=http://127.0.0.1:8424"),
                         ("/", "127.0.0.1", 8424, "home.example"))
        self.assertEqual(rb3_server.parse_mount("home.example/wii=http://127.0.0.1:8421"),
                         ("/wii/", "127.0.0.1", 8421, "home.example"))
        self.assertEqual(rb3_server.parse_mount("/=http://127.0.0.1:8424"),
                         ("/", "127.0.0.1", 8424, None))
        for bad in ("/xenon", "=http://127.0.0.1:1", "//=http://127.0.0.1:1",
                    "h.example:80/=http://127.0.0.1:1", "h.example/a/b=http://127.0.0.1:1",
                    "/a/b=http://127.0.0.1:1",
                    "/api=http://127.0.0.1:1", "/x=http://192.168.8.2:80",
                    "/x=https://127.0.0.1:1", "/x=http://127.0.0.1",
                    "/x=http://127.0.0.1:1/sub"):
            with self.assertRaises(SystemExit, msg=bad):
                rb3_server.parse_mount(bad)


if __name__ == "__main__":
    unittest.main(verbosity=1)
