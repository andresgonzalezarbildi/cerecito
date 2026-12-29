from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import launcher
from cash_tasks import CashTasks
from workspace_store import Store
from workspace_jobs import Jobs


class CashTaskTests(unittest.TestCase):
    def test_cancel_stops_worker_preserves_checkpoint_and_allows_next_task(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            store = Store(folder / 'datos')
            marker = store.directory / 'checkpoint.json'
            worker = folder / 'worker.py'
            worker.write_text(f"""
import json
from pathlib import Path
import sys
from time import sleep

sys.path.insert(0, {str(ROOT / 'src/backend')!r})
from process_locks import process_lock
from workspace_store import Store

directory, request, output = map(Path, sys.argv[1:])
job = json.loads(request.read_text(encoding='utf-8'))
store = Store(directory, recover_jobs=False)
with process_lock(store.directory / 'estado/bot.lock'):
    if job['action'] == 'execute':
        (directory / 'checkpoint.json').write_text(json.dumps({{'step': 'movement_intent'}}))
        sleep(30)
    else:
        Path(output).write_text(json.dumps({{'result': {{'completed': True}}}}))
""", encoding='utf-8')
            tasks = CashTasks(worker)
            with patch.object(launcher, 'SERVICE', store), patch.object(launcher, 'CASH_TASKS', tasks):
                server = ThreadingHTTPServer(('127.0.0.1', 0), launcher.Handler)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()

                def post(action, payload):
                    request = Request(f'http://127.0.0.1:{server.server_port}/api/cash/{action}',
                                      data=json.dumps(payload).encode(),
                                      headers={'Content-Type': 'application/json', 'X-Cerecito-Token': launcher.SESSION_TOKEN})
                    with urlopen(request, timeout=10) as response:
                        return json.load(response)

                try:
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        first = executor.submit(post, 'execute', {'ids': []})
                        try:
                            deadline = monotonic() + 5
                            while not marker.exists() and monotonic() < deadline and not first.done():
                                sleep(0.025)
                            self.assertTrue(marker.exists())
                            active = post('task', {})['task']
                            self.assertEqual(active['action'], 'execute')
                            self.assertFalse(post('cancel', {'id': 'otra-tarea'})['cancelled'])
                            self.assertEqual(post('task', {})['task']['id'], active['id'])
                            self.assertTrue(post('cancel', {'id': active['id']})['cancelled'])
                            self.assertEqual(first.result(timeout=5), {'cancelled': True})
                            self.assertIsNone(post('task', {})['task'])
                            self.assertEqual(post('audit', {}), {'completed': True})
                            self.assertEqual(json.loads(marker.read_bytes())['step'], 'movement_intent')
                        finally:
                            active = tasks.status()
                            if active:
                                tasks.cancel(active['id'])
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()

    def test_cash_worker_does_not_mark_a_running_job_as_interrupted(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            store = Store(directory)
            store.configure({'rut': '000000000001'})
            with store.connect() as db:
                db.execute("INSERT INTO jobs(id,company,status,data) VALUES('carga','000000000001','running','{}')")
            with self.assertRaisesRegex(ValueError, 'Esperá a que termine el trabajo'):
                CashTasks().run(directory, 'audit', {})
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='carga'").fetchone()[0], 'running')


    def test_invoice_and_monthly_report_can_both_be_cancelled_and_retried(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            store = Store(folder / 'datos')
            store.configure({'rut': '000000000001'})
            worker = folder / 'worker.py'
            worker.write_text("""
import json
from pathlib import Path
import sys
from time import sleep

directory, request, result = map(Path, sys.argv[1:])
job = json.loads(request.read_text())
if job['action'] == 'invoice' or job['payload'].get('wait'):
    signal = request.with_suffix('.cancel')
    while not signal.exists():
        sleep(0.02)
    (directory / (job['action'] + '-detenida')).touch()
else:
    result.write_text(json.dumps({'result': {'filename': 'Zeta.zip', 'archive': 'UEs='}}))
""", encoding='utf-8')
            runner = CashTasks(worker)
            jobs = Jobs(store, tasks=runner)
            event = jobs.events['facturas'] = Event()
            with store.connect() as db:
                db.execute("INSERT INTO jobs(id,company,status,data) VALUES('facturas','000000000001','queued','{}')")
            with ThreadPoolExecutor(max_workers=1) as executor:
                first = executor.submit(jobs.work, 'facturas', {}, True, event)
                try:
                    deadline = monotonic() + 5
                    while runner.status() is None and monotonic() < deadline and not first.done():
                        sleep(0.02)
                    self.assertEqual(runner.status()['action'], 'invoice')
                    jobs.cancel('facturas')
                    first.result(timeout=5)
                finally:
                    task = runner.status()
                    if task:
                        runner.cancel(task['id'])
            self.assertTrue((store.directory / 'invoice-detenida').exists())
            self.assertEqual(jobs.list()[0]['status'], 'cancelled')
            with ThreadPoolExecutor(max_workers=1) as executor:
                download = executor.submit(runner.run, store.directory, 'download-month', {'wait': True})
                try:
                    deadline = monotonic() + 5
                    while runner.status() is None and monotonic() < deadline and not download.done():
                        sleep(0.02)
                    task = runner.status()
                    self.assertEqual(task['action'], 'download-month')
                    self.assertTrue(runner.cancel(task['id']))
                    self.assertEqual(download.result(timeout=5), {'cancelled': True})
                finally:
                    task = runner.status()
                    if task:
                        runner.cancel(task['id'])
            self.assertTrue((store.directory / 'download-month-detenida').exists())
            self.assertEqual(runner.run(store.directory, 'download-month', {})['filename'], 'Zeta.zip')
