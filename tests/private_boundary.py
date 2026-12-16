"""Executed by a real Pi bash tool under private_smoke's disposable login."""
from pathlib import Path
import os
import socket
import sys

home = Path.cwd().parents[3]
assert home.parent.name.startswith('ab-smoke.') and Path.home() == home
assert (home / 'settings').read_text() == 'original'
(home / 'external-project' / 'report.txt').write_text('outside project works')
print('NATIVE_HOME_OK')
with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=2):
    print('LOCAL_NETWORK_OK')
# A shell is not Pi's pane-status client, even with a shared login environment.
with socket.socket(socket.AF_UNIX) as channel:
    channel.settimeout(1)
    try:
        channel.connect(os.environ['AB_SOCKET'])
        channel.sendall(b'POST /status HTTP/1.0\r\nContent-Length: 2\r\n\r\n{}')
        assert not channel.recv(1024)
    except (ConnectionResetError, BrokenPipeError):
        pass
print('SIDE_CHANNEL_DENIED')
