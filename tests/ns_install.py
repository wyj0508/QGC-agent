"""Install/doctor/uninstall under a temporary prefix in an isolated namespace."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    if os.geteuid() != 0 or Path('/proc/self/uid_map').read_text().split() == ['0', '0', '4294967295']:
        raise RuntimeError('only run inside unshare -Urn')
    with tempfile.TemporaryDirectory() as tmp:
        prefix = Path(tmp)/'prefix with spaces'
        app = prefix/'share/qgc-agent'
        env = dict(os.environ, QGC_AGENT_INSTALL_PREFIX=str(prefix),
                   QGC_AGENT_SKIP_DESKTOP='1', QGC_AGENT_HOME=str(app),
                   XDG_CONFIG_HOME=tmp+'/config', XDG_CACHE_HOME=tmp+'/cache')
        install = subprocess.run(['bash', 'install.sh'], env=env, text=True, capture_output=True)
        assert install.returncode == 0, install.stdout+install.stderr
        assert 'Name=QGC-Agent\n' in (prefix/'share/applications/qgc-agent-app.desktop').read_text()
        assert (app/'qgc_agent/link_helper.py').exists()
        assert (app/'tools/cleanup_rules.sh').exists()
        doctor = subprocess.run([str(prefix/'bin/qgc-agent'), 'doctor'], env=env,
                                text=True, capture_output=True)
        assert doctor.returncode == 0, doctor.stdout+doctor.stderr
        details = json.loads(doctor.stdout)
        assert details['nfqueue_available'] and str(app) in details['nfqueue_lib']
        uninstall = subprocess.run(['bash', 'uninstall.sh'], env=env, text=True, capture_output=True)
        assert uninstall.returncode == 0, uninstall.stdout+uninstall.stderr
        assert not app.exists() and not (prefix/'bin/qgc-agent').exists()
        print('PASS temporary-prefix install, new desktop name, vendored native library, installed doctor and uninstall')


if __name__ == '__main__':
    main()
