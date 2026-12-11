"""Real offscreen GUI start/stop with helper rules, inside unshare -Urn only."""
import os
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
import socket
import sys
import tempfile
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PyQt5.QtWidgets import QApplication
from qgc_agent.config import AppConfig, ConfigService
from qgc_agent.netctl import NetCtl
from qgc_agent.ui import MainWindow
from ns_e2e import LINK, QGC, PX4, command, heartbeat


def main():
    if os.geteuid() != 0 or Path('/proc/self/uid_map').read_text().split() == ['0', '0', '4294967295']:
        raise RuntimeError('run only inside unshare -Urn')
    with tempfile.TemporaryDirectory() as tmp:
        os.environ['XDG_RUNTIME_DIR'] = tmp
        os.environ['XDG_CACHE_HOME'] = tmp+'/cache'
        app = QApplication([])
        config = AppConfig(link=LINK, skills_root=tmp+'/skills')
        service = ConfigService(tmp+'/config.json', legacy_reader=lambda: None)
        service.save(config)
        window = MainWindow(service)
        qgc, px4 = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        qgc.bind(QGC)
        px4.bind(PX4)
        qgc.settimeout(2)
        px4.settimeout(2)
        net = NetCtl(LINK)

        def pump_until(condition):
            deadline = time.monotonic()+5
            while time.monotonic() < deadline:
                app.processEvents()
                if condition():
                    return
                time.sleep(.01)
            raise AssertionError('GUI operation timed out: '+window.logs.text.toPlainText())

        try:
            window._on_start_link()
            pump_until(lambda: window.runtime is not None)
            assert net.installed()[0]
            qgc.sendto(command(), PX4)
            assert px4.recvfrom(65535) == (command(), QGC)
            px4.sendto(heartbeat(), QGC)
            assert qgc.recvfrom(65535) == (heartbeat(), PX4)
            pump_until(lambda: window.telemetry.count() == 1)
            assert window.config.demo.modify is False
            assert (Path(tmp)/'cache/qgc-agent/status.json').exists()
            window._on_stop_link()
            pump_until(lambda: window.runtime is None)
            assert not net.installed()[0]
            qgc.sendto(command(), PX4)
            assert px4.recvfrom(65535) == (command(), QGC)
            assert (Path(tmp)/'cache/qgc-agent/qgc-agent.log').exists()
            print('PASS real GUI background start, telemetry, persistent diagnostics, stop and restored direct traffic')
        finally:
            window.close()
            qgc.close()
            px4.close()
            net.cleanup()


if __name__ == '__main__':
    main()
