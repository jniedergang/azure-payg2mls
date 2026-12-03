import socket
import threading
import unittest
from payg2mls import health


class HealthTest(unittest.TestCase):
    def test_tcp_open_port(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def accept_and_close():
            conn, _ = srv.accept()
            conn.close()

        threading.Thread(target=accept_and_close, daemon=True).start()
        self.assertTrue(health.check("tcp:127.0.0.1:%d" % port, timeout_s=3))
        srv.close()

    def test_tcp_closed_port_times_out(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.assertFalse(health.check("tcp:127.0.0.1:%d" % port, timeout_s=2))

    def test_probe_vm_uses_guest(self):
        class G:
            def run(self, vm, script):
                self.vm, self.script = vm, script
                return "UP"
        g = G()
        self.assertTrue(health.check("http://10.0.0.50/", guest=g, probe_vm="client", timeout_s=5))
        self.assertEqual(g.vm, "client")
        self.assertIn("curl", g.script)

    def test_bad_spec(self):
        with self.assertRaises(ValueError):
            health.check("ftp://x")


if __name__ == "__main__":
    unittest.main()
