import unittest

from payg2mls import repos

OK_OUT = """version 9.6
repo susemanager:sll-9-updates-x86_64 ok suma-proxy.corp.example
repo susemanager:sll-as-9-updates-x86_64 ok suma-proxy.corp.example
reg suma venv-salt-minion suma-proxy.corp.example
reg suma-channels yes
"""


class ParseTest(unittest.TestCase):
    def test_ready_when_suse_repositories_answer_and_the_system_is_registered(self):
        r = repos.evaluate(repos.parse(OK_OUT), 9)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["findings"], [])
        self.assertEqual([x["id"] for x in r["repos"]], ["susemanager:sll-9-updates-x86_64", "susemanager:sll-as-9-updates-x86_64"])
        self.assertEqual(r["registration"], ["suma venv-salt-minion suma-proxy.corp.example", "suma-channels yes"])

    def test_unreachable_repository_and_missing_packages_warn(self):
        out = OK_OUT.replace("sll-as-9-updates-x86_64 ok suma-proxy.corp.example",
                             "sll-as-9-updates-x86_64 fail suma-proxy.corp.example Curl error (28): Timeout was reached")
        out += "missing acme-agent\nmissing zabbix-agent\n"
        r = repos.evaluate(repos.parse(out), 9)
        self.assertEqual(r["status"], "warn")
        self.assertTrue(any("sll-as-9" in f and "Timeout" in f for f in r["findings"]))
        self.assertTrue(any("2 packages" in f and "acme-agent" in f for f in r["findings"]))

    def test_no_repository_at_all_fails(self):
        r = repos.evaluate(repos.parse("version 9.6\n"), 9)
        self.assertEqual(r["status"], "fail")
        self.assertTrue(any("no repository" in f for f in r["findings"]))
        self.assertTrue(any("not registered" in f for f in r["findings"]))

    def test_repositories_of_another_version_or_vendor_warn(self):
        out = "version 9.6\nrepo rhel-9-for-x86_64-baseos-rhui-rpms ok rhui4-1.microsoft.com\nreg suseconnect 0\n"
        r = repos.evaluate(repos.parse(out), 9)
        self.assertEqual(r["status"], "warn")
        self.assertTrue(any("no SUSE Liberty Linux / MLS repository for EL9" in f for f in r["findings"]))
        out = OK_OUT.replace("sll-9", "sll-8").replace("sll-as-9", "sll-as-8")
        self.assertTrue(any("EL9" in f for f in repos.evaluate(repos.parse(out), 9)["findings"]))

    def test_script_quotes_the_package_list(self):
        s = repos.script(["httpd", "a'b; rm -rf /"])
        self.assertNotIn("rm -rf /", s)  # carried base64-encoded
        self.assertIn("trap - ERR", s)


if __name__ == "__main__":
    unittest.main()
