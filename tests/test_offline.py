import contextlib
import io
import os
import unittest
import urllib.request
from unittest import mock

from payg2mls import __version__, cli, doctor, health, inventory
from payg2mls.azure import AzError


class Health(unittest.TestCase):
    def proxies(self, spec):
        opener = health._opener(spec)
        handlers = [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        return handlers[0].proxies if handlers else {}

    @mock.patch.dict(os.environ, {"https_proxy": "http://proxy.corp:3128", "http_proxy": "http://proxy.corp:3128"})
    def test_private_addresses_bypass_the_proxy(self):
        for spec in ("http://10.0.0.50/health", "https://172.16.4.2:8443/", "http://192.168.1.1/",
                     "http://127.0.0.1:8080/", "http://[fd00::5]/", "http://169.254.1.1/"):
            self.assertEqual(self.proxies(spec), {}, spec)

    @mock.patch.dict(os.environ, {"https_proxy": "http://proxy.corp:3128", "http_proxy": "http://proxy.corp:3128"})
    def test_names_and_public_addresses_follow_the_environment(self):
        for spec in ("http://app.example.com/health", "http://20.1.2.3/"):
            self.assertIn("http", self.proxies(spec), spec)


class Doctor(unittest.TestCase):
    def test_network_errors_are_recognised(self):
        self.assertTrue(doctor._network_error(AzError("1", "HTTPSConnectionPool: Max retries exceeded (ProxyError)", [])))
        self.assertTrue(doctor._network_error(AzError("1", "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate", [])))
        self.assertFalse(doctor._network_error(AzError("1", "Please run 'az login' to setup account.", [])))


class Packaging(unittest.TestCase):
    def test_version_flag(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            cli._parser().parse_args(["--version"])
        self.assertEqual(e.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), "payg2mls " + __version__)

    def test_inventory_script_is_package_data(self):
        self.assertTrue(inventory.collect_script().startswith("#!"))
