import contextlib
import datetime
import hashlib
import http.server
import io
import json
import os
import struct
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import cosmovisor_prep as cp  # noqa: E402


def read(path):
    with open(path, "rb") as f:
        return f.read()


def tiny_elf(machine=62, payload=b""):
    """Smallest ELF64 header with no program or section headers: reads as static."""
    hdr = bytearray(64)
    hdr[:4] = b"\x7fELF"
    hdr[4], hdr[5], hdr[6] = 2, 1, 1
    struct.pack_into("<HHI", hdr, 16, 2, machine, 1)
    struct.pack_into("<H", hdr, 52, 64)
    return bytes(hdr) + payload


def buildinfo(version, modinfo):
    """A Go >= 1.18 .go.buildinfo blob (inline strings)."""
    def varstr(b):
        out, n = bytearray(), len(b)
        while True:
            c = n & 0x7F
            n >>= 7
            out.append(c | (0x80 if n else 0))
            if not n:
                return bytes(out) + b
    head = b"\xff Go buildinf:" + bytes([8, 2])
    head += b"\0" * (32 - len(head))
    sentinel = b"0" * 16
    return head + varstr(version.encode()) + varstr(sentinel + modinfo.encode() + b"\n" + sentinel[:15] + b"\n")


class Pure(unittest.TestCase):
    def test_split_checksum(self):
        url, algo, digest = cp.split_checksum("https://x.io/gaiad-linux-amd64?checksum=sha256:ABCD&x=1")
        self.assertEqual((url, algo, digest), ("https://x.io/gaiad-linux-amd64?x=1", "sha256", "abcd"))
        self.assertEqual(cp.split_checksum("https://x.io/a.zip"), ("https://x.io/a.zip", None, None))

    def test_plan_binaries_and_pick(self):
        info = json.dumps({"binaries": {"linux/amd64": "https://a", "any": "https://b"}})
        bins = cp.plan_binaries(info)
        self.assertEqual(cp.pick_url(bins, "linux/amd64"), "https://a")
        self.assertEqual(cp.pick_url(bins, "linux/arm64"), "https://b")
        self.assertEqual(cp.plan_binaries("just text"), {})
        with self.assertRaises(cp.PrepError):
            cp.pick_url({}, "linux/amd64")

    def test_choose_member(self):
        self.assertEqual(cp.choose_member(["x/README", "x/bin/gaiad"], "gaiad", lambda n: False), "x/bin/gaiad")
        self.assertEqual(cp.choose_member(["axelard-linux-amd64-v1.6.2"], "axelard", lambda n: False),
                         "axelard-linux-amd64-v1.6.2")
        self.assertEqual(cp.choose_member(["notes.txt", "node"], "lavad", lambda n: n == "node"), "node")
        with self.assertRaises(cp.PrepError):
            cp.choose_member(["a", "b"], "lavad", lambda n: True)

    def test_elf_static(self):
        info = cp.elf_info(tiny_elf())
        self.assertEqual((info["arch"], info["static"], info["needed"]), ("amd64", True, []))
        self.assertEqual(cp.elf_info(tiny_elf(183))["arch"], "arm64")
        with self.assertRaises(cp.PrepError):
            cp.elf_info(b"#!/bin/sh\n")

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs a Linux ELF interpreter")
    def test_elf_dynamic_real(self):
        info = cp.elf_info(read(sys.executable))
        self.assertEqual(info["static"], not info["interp"] and not info["needed"])

    def test_go_buildinfo(self):
        mod = ("path\tgithub.com/x/app/cmd/appd\nmod\tgithub.com/x/app\tv1.2.3\th1:a=\n"
               "dep\tgithub.com/CosmWasm/wasmvm/v2\tv2.3.7-rc.4\n=>\tgithub.com/x/wasmvm-private/v2\tv2.3.7-rc.4\th1:b=\n"
               "dep\tgithub.com/other/lib\tv0.1.0\th1:c=")
        go = cp.go_buildinfo(tiny_elf(payload=b"\0" * 7 + buildinfo("go1.26.10", mod)))
        self.assertEqual(go["version"], "go1.26.10")
        self.assertEqual(go["main"], ("github.com/x/app", "v1.2.3"))
        path, dep = cp.wasmvm_dep(go)
        self.assertEqual(path, "github.com/CosmWasm/wasmvm/v2")
        self.assertEqual(dep["replace"], "github.com/x/wasmvm-private/v2 v2.3.7-rc.4")

    def test_extract_zip_and_tar(self):
        elf = tiny_elf()
        with tempfile.TemporaryDirectory() as d:
            z = os.path.join(d, "a.zip")
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("README.md", "hi")
                f.writestr("bin/lavad", elf)
            self.assertEqual(cp.extract_binary(z, "https://x/a.zip", "lavad"), ("bin/lavad", elf))
            t = os.path.join(d, "a.tar.gz")
            with tarfile.open(t, "w:gz") as f:
                ti = tarfile.TarInfo("gaia/gaiad")
                ti.size = len(elf)
                f.addfile(ti, io.BytesIO(elf))
            self.assertEqual(cp.extract_binary(t, "https://x/a.tar.gz", "gaiad"), ("gaia/gaiad", elf))

    def test_install_idempotent_and_force(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "upgrades", "v2", "bin", "appd")
            self.assertEqual(cp.install(b"one", target, False), "installed")
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o755)
            self.assertIn("already in place", cp.install(b"one", target, False))
            with self.assertRaises(cp.PrepError):
                cp.install(b"two", target, False)
            self.assertIn("replaced", cp.install(b"two", target, True))
            self.assertEqual(read(target), b"two")
            self.assertEqual(len([n for n in os.listdir(os.path.dirname(target)) if ".bak-" in n]), 1)


class FakeChain(http.server.BaseHTTPRequestHandler):
    elf = tiny_elf()
    plan = None

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/cosmos/upgrade/v1beta1/current_plan":
            body = json.dumps({"plan": self.plan}).encode()
        elif p.startswith("/cosmos/base/tendermint/v1beta1/blocks/"):
            h = 1000 if p.endswith("latest") else int(p.rsplit("/", 1)[1])
            t = (datetime.datetime(2026, 11, 26) + datetime.timedelta(seconds=6 * h)).strftime("%Y-%m-%dT%H:%M:%SZ")
            body = json.dumps({"block": {"header": {"height": str(h), "time": t}}}).encode()
        elif p == "/appd.zip":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("appd", self.elf)
            body = buf.getvalue()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeChain)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cp.main(list(args))
        return code, out.getvalue()

    def test_no_plan(self):
        FakeChain.plan = None
        code, out = self.run_main("--rest", self.base, "--name", "appd", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("No upgrade scheduled", out)

    def test_plan_install(self):
        zip_sha = hashlib.sha256()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("appd", FakeChain.elf)
        zip_sha.update(buf.getvalue())
        info = {"binaries": {"linux/amd64": self.base + "/appd.zip?checksum=sha256:" + zip_sha.hexdigest()}}
        FakeChain.plan = {"name": "v2.0.0", "height": "1200", "info": json.dumps(info)}
        with tempfile.TemporaryDirectory() as home:
            code, out = self.run_main("--rest", self.base, "--name", "appd", "--home", home)
            self.assertEqual(code, 0, out)
            self.assertIn("Plan:     v2.0.0 at height 1200", out)
            target = os.path.join(home, "cosmovisor", "upgrades", "v2.0.0", "bin", "appd")
            self.assertEqual(read(target), FakeChain.elf)

    def test_checksum_mismatch(self):
        FakeChain.plan = None
        code, out = self.run_main("--plan", "v2", "--name", "appd", "--dry-run",
                                  "--url", self.base + "/appd.zip", "--sha256", "00" * 32)
        self.assertEqual(code, 2)
        self.assertIn("MISMATCH", out)

    def test_no_checksum_refused(self):
        with self.assertRaises(cp.PrepError):
            self.run_main("--plan", "v2", "--name", "appd", "--dry-run", "--url", self.base + "/appd.zip")


if __name__ == "__main__":
    unittest.main()
