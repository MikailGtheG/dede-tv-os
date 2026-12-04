#!/usr/bin/env python3
"""dede-dyndns (AAAA follows the device's IPv6) and the ipv6/dyndns requests of dede-admin-apply."""
import base64
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIBEXEC = ROOT / "build/config/includes.chroot/usr/local/libexec"
IF_INET6 = """\
00000000000000000000000000000001 01 80 10 80       lo
fe80000000000000021122fffe334455 02 40 20 80   enp0s3
fd001234000000000000000000000001 02 40 00 80   enp0s3
2a0212340000000011aabbccddeeff00 02 40 00 01   enp0s3
2a020000000000000000000000000002 02 40 00 20   enp0s3
2a0212340000000002112233fe445566 02 40 00 00   enp0s3
2a000000000000000000000000000077 05 80 00 80 tailscale0
"""


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class DynDnsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        os.environ.update(CREDENTIALS_DIRECTORY=str(self.tmp), DEDE_DYNDNS_STATUS=str(self.tmp / "status.json"),
                          DEDE_IF_INET6=str(self.tmp / "if_inet6"))
        self.dyndns = load("dede_dyndns", LIBEXEC / "dede-dyndns")
        (self.tmp / "if_inet6").write_text(IF_INET6)
        (self.tmp / "dyndns").write_text("URL=https://opa.dedyn.io:geheim%21@update.dedyn.io/?myipv6=<ipv6>&myipv4=preserve\n")
        self.sent = []

    def opener(self, answer=b"good\n"):
        def open_(request, timeout):
            self.sent.append(request)
            return Reply(answer)
        return open_

    def test_picks_the_stable_global_address(self):
        # Not loopback, link-local, ULA, temporary (01), deprecated (20) or a tunnel.
        self.assertEqual(self.dyndns.stable_address(IF_INET6), "2a02:1234::211:2233:fe44:5566")
        self.assertIsNone(self.dyndns.stable_address(IF_INET6.splitlines()[0]))

    def test_urls(self):
        valid = self.dyndns.valid_url
        self.assertTrue(valid("https://u:p@dyndns.example.org/nic/update?myip=<ipv6>"))
        for url in ("http://dyndns.example.org/?ip=<ipv6>", "https://dyndns.example.org/?ip=1",
                    "https://dyndns.example.org/?ip=<ipv6> x", "https:///?ip=<ipv6>", "file:///etc/passwd<ipv6>"):
            self.assertFalse(valid(url), url)

    def test_updates_only_when_needed(self):
        self.assertEqual(self.dyndns.main(now=1000, opener=self.opener()), 0)
        request = self.sent[-1]
        self.assertEqual(request.full_url,
                         "https://update.dedyn.io/?myipv6=2a02:1234::211:2233:fe44:5566&myipv4=preserve")
        self.assertEqual(request.get_header("Authorization"),
                         "Basic " + base64.b64encode(b"opa.dedyn.io:geheim!").decode())
        status = json.loads((self.tmp / "status.json").read_text())
        self.assertEqual((status["state"], status["answer"]), ("ok", "good"))
        self.dyndns.main(now=2000, opener=self.opener())
        self.assertEqual(len(self.sent), 1, "same address, no new update")
        self.dyndns.main(now=1000 + 25 * 3600, opener=self.opener())
        self.assertEqual(len(self.sent), 2, "daily refresh")

    def test_failures_are_reported_and_retried(self):
        self.assertEqual(self.dyndns.main(now=1000, opener=self.opener(b"badauth")), 1)
        self.assertEqual(json.loads((self.tmp / "status.json").read_text())["state"], "failed")
        self.dyndns.main(now=1300, opener=self.opener())
        self.assertEqual(len(self.sent), 2)

    def test_without_ipv6(self):
        (self.tmp / "if_inet6").write_text(IF_INET6.splitlines()[0])
        self.assertEqual(self.dyndns.main(now=1000, opener=self.opener()), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(json.loads((self.tmp / "status.json").read_text())["state"], "no-ipv6")


class ApplyIpv6Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        self.state = self.tmp / "state"
        (self.state / "requests").mkdir(parents=True)
        systemctl = self.tmp / "systemctl"
        systemctl.write_text(f"#!/bin/sh\necho \"$@\" >> '{self.tmp / 'systemctl.log'}'\n")
        systemctl.chmod(0o755)
        os.environ.update(DEDE_ADMIN_STATE=str(self.state), DEDE_IPV6_CONFIG=str(self.tmp / "etc/ipv6.conf"),
                          DEDE_DYNDNS_CONFIG=str(self.tmp / "etc/dyndns.conf"), DEDE_SYSTEMCTL=str(systemctl),
                          DEDE_DYNDNS_BIN=str(LIBEXEC / "dede-dyndns"),
                          DEDE_VIRTUAL_SYNC=str(LIBEXEC / "dede-virtual-sync"))
        self.apply = load("dede_admin_apply_ipv6", LIBEXEC / "dede-admin-apply")
        self.count = 0

    def request(self, **body):
        self.count += 1
        request_id = f"{self.count:032x}"
        (self.state / "requests" / f"{request_id}.json").write_text(json.dumps({"id": request_id, **body}))
        self.apply.main()
        return json.loads((self.state / "results" / f"{request_id}.json").read_text())

    def test_router_and_name(self):
        self.assertTrue(self.request(kind="ipv6", router="fritzbox", name="Dede-TV.abc123.myfritz.net")["ok"])
        self.assertEqual((self.tmp / "etc/ipv6.conf").read_text().splitlines()[1:],
                         ["ROUTER=fritzbox", "NAME=dede-tv.abc123.myfritz.net", "DYNDNS=off"])
        self.assertTrue(self.request(kind="ipv6", router="vodafone", name="")["ok"])
        for router, name in (("speedport", ""), ("vodafone", "-bad-.example"), ("vodafone", "a b.de"),
                             ("vodafone", "localhost")):
            self.assertEqual(self.request(kind="ipv6", router=router, name=name)["error"], "bad-request")

    def test_dyndns_url_stays_root_only(self):
        url = "https://u:secret@update.dedyn.io/?myipv6=<ipv6>"
        self.assertTrue(self.request(kind="dyndns", url=url)["ok"])
        conf = self.tmp / "etc/dyndns.conf"
        self.assertEqual(conf.read_text(), f"URL={url}\n")
        self.assertEqual(conf.stat().st_mode & 0o777, 0o600)
        self.assertIn("DYNDNS=on", (self.tmp / "etc/ipv6.conf").read_text())
        self.assertIn("start --no-block dede-dyndns.service", (self.tmp / "systemctl.log").read_text())
        self.assertEqual(self.request(kind="dyndns", url="http://x.example/<ipv6>")["error"], "bad-request")
        self.assertTrue(self.request(kind="dyndns", url="")["ok"])
        self.assertFalse(conf.exists())
        self.assertIn("DYNDNS=off", (self.tmp / "etc/ipv6.conf").read_text())


if __name__ == "__main__":
    unittest.main()
