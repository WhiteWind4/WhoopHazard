import base64
from contextlib import closing
from pathlib import Path
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import Request, urlopen

import socketio


class DatabaseRestoreTest(unittest.TestCase):
    def test_only_complete_restore_replaces_active_database(self):
        server = Path(__file__).resolve().parents[1] / 'server'
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                port = listener.getsockname()[1]
            (data / 'config.json').write_text(json.dumps({'GENERAL': {'HTTP_PORT': port}}))
            log_path = data / 'server.log'
            with log_path.open('w') as log:
                process = subprocess.Popen(
                    [sys.executable, 'server.py', '--data', directory, '--mock-nodes', '4'],
                    cwd=server, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                )
                client = socketio.Client(reconnection=False, request_timeout=5)
                try:
                    self.check_restores(data, port, process, client)
                except Exception:
                    sys.stderr.write(log_path.read_text()[-6000:])
                    raise
                finally:
                    client.disconnect()
                    process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

    def check_restores(self, data, port, process, client):
        url = f'http://127.0.0.1:{port}'
        headers = {'Authorization': 'Basic ' + base64.b64encode(b'admin:rotorhazard').decode()}
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail('RotorHazard exited before startup')
            try:
                with urlopen(Request(url + '/format', headers=headers), timeout=1):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            self.fail('RotorHazard did not start')
        client.connect(url, headers=headers, wait_timeout=5)
        results = []
        client.on('database_restore_done', lambda *_: results.append('success'))
        client.on('database_restore_failed', lambda *_: results.append('failure'))

        live = data / 'database.db'
        archive = data / 'db_bkp' / 'Event.db'
        empty = archive.with_name('Empty.db')
        broken = archive.with_name('Broken.db')
        archive.parent.mkdir(exist_ok=True)
        client.call('add_pilot', timeout=5)
        with closing(sqlite3.connect(live)) as active:
            with closing(sqlite3.connect(archive)) as backup:
                active.backup(backup)
                backup.execute("UPDATE pilot SET callsign = 'Archived'")
                backup.commit()
        empty.touch()
        broken.write_bytes(archive.read_bytes())
        with closing(sqlite3.connect(broken)) as corrupt:
            corrupt.execute("INSERT INTO pilot_attribute (id,name,value) VALUES (99999,'test','broken')")
            corrupt.commit()

        def callsigns():
            with closing(sqlite3.connect(live)) as db:
                return db.execute('SELECT callsign FROM pilot ORDER BY id').fetchall()

        def restore(source, expected):
            previous = len(results)
            client.emit('restore_database', {'backup_file': source.name})
            deadline = time.monotonic() + 12
            while len(results) == previous and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(results[previous:], [expected])

        original = callsigns()
        self.assertEqual(len(original), 1)
        for invalid in (empty, broken):
            with self.subTest(archive=invalid.name):
                restore(invalid, 'failure')
                self.assertEqual(callsigns(), original)
        restore(archive, 'success')
        self.assertEqual(callsigns(), [('Archived',)])


if __name__ == '__main__':
    unittest.main()
