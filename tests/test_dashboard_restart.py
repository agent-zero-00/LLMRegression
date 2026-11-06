"""Real dashboard HTTP sockets and listener ownership; no model/backend stand-ins."""
import os
import socket
import threading
import unittest
from urllib.request import ProxyHandler,build_opener

from llmregression.dashboard import DashboardHandler,LocalDashboardServer


class DashboardRestartTests(unittest.TestCase):
    def test_second_active_dashboard_listener_is_rejected(self):
        with LocalDashboardServer(('127.0.0.1',0),DashboardHandler) as first:
            with self.assertRaises(OSError):
                with LocalDashboardServer(first.server_address,DashboardHandler):
                    pass
            if os.name=='nt':
                self.assertEqual(first.socket.getsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE),1)

    @unittest.skipIf(os.name=='nt','POSIX quick rebind contract; Windows retains exclusive-address policy')
    def test_posix_actual_http_close_then_same_port_restart(self):
        address=('127.0.0.1',0)
        opener=build_opener(ProxyHandler({}))
        for iteration in range(3):
            server=LocalDashboardServer(address,DashboardHandler)
            address=server.server_address
            worker=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01},daemon=True)
            worker.start()
            try:
                with opener.open('http://127.0.0.1:'+str(address[1])+'/compare',timeout=5) as response:
                    self.assertEqual(response.status,200)
                    self.assertIn(b'id="case-section"',response.read())
            finally:
                server.shutdown();server.server_close();worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
