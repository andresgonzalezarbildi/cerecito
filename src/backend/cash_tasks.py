"""Ejecuta trabajos de Zeta en un Python que se puede detener."""
from dataclasses import dataclass
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4


@dataclass
class ActiveCashTask:
    id: str
    action: str
    process: subprocess.Popen
    stop_file: Path
    cancelling: bool = False


class CashTasks:
    def __init__(self, worker=None):
        self._worker = Path(worker) if worker else Path(__file__).resolve()
        self._lock = Lock()
        self._active = None

    def status(self):
        with self._lock:
            task = self._active
            if task is None or task.process.poll() is not None:
                return None
            return {'id': task.id, 'action': task.action, 'cancelling': task.cancelling}

    def run(self, directory, action, payload, *, task_id=None, cancelled=None):
        with TemporaryDirectory(prefix='cerecito-zeta-') as folder:
            request = Path(folder) / 'pedido.json'
            result = Path(folder) / 'resultado.json'
            stop_file = request.with_suffix('.cancel')
            request.write_text(json.dumps({'action': action, 'payload': payload}), encoding='utf-8')
            with self._lock:
                if cancelled is not None and cancelled():
                    return {'cancelled': True}
                if self._active is not None:
                    raise ValueError('Ya hay una tarea de Zeta en curso.')
                process = subprocess.Popen(
                    [sys.executable, str(self._worker), str(directory), str(request), str(result)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                )
                task = self._active = ActiveCashTask(task_id or uuid4().hex, action, process, stop_file)
            try:
                code = process.wait()
                with self._lock:
                    if task.cancelling:
                        return {'cancelled': True}
                if code != 0 or not result.is_file():
                    raise ValueError('El proceso de Zeta se cerró. Revisá los resultados antes de reintentar.')
                reply = json.loads(result.read_text(encoding='utf-8'))
                if 'error' in reply:
                    raise ValueError(reply['error'])
                return reply['result']
            finally:
                with self._lock:
                    if self._active is task:
                        self._active = None

    def cancel(self, task_id):
        with self._lock:
            task = self._active
            if task is None or task.id != task_id or task.process.poll() is not None:
                return False
            task.stop_file.touch()
            task.cancelling = True
        try:
            task.process.wait(timeout=1.2 if task.action in {'invoice', 'comparison', 'download-month'} else 0)
        except subprocess.TimeoutExpired:
            try:
                task.process.terminate()
            except OSError:
                if task.process.poll() is None:
                    raise
            try:
                task.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                task.process.kill()
                task.process.wait(timeout=3)
        # Rehabilitar el módulo recién cuando el proceso liberó su bloqueo nativo.
        with self._lock:
            if self._active is task:
                self._active = None
        return True


def work(directory, request, output):
    os.environ['CERECITO_DATA_DIR'] = str(Path(directory).resolve())
    from workspace_store import Store

    job = json.loads(Path(request).read_text(encoding='utf-8'))
    payload = job['payload']
    cancelled = Path(request).with_suffix('.cancel').exists
    try:
        store = Store(directory, recover_jobs=False)
        if job['action'] == 'execute':
            from cash_execution import execute_approved
            result = execute_approved(store, payload['ids'], payload.get('fee_ids', ()),
                                      payload.get('workbook_id'))
        elif job['action'] == 'audit':
            from cash_audit import audit_cash
            result = audit_cash(store)
        elif job['action'] == 'invoice':
            from workspace_jobs import Jobs, record_invoice_progress
            batch = payload['batch']
            def progress(item):
                record_invoice_progress(store, payload['job'], batch, item)
            result = {'code': Jobs.real_runner(batch, payload['save'], progress, cancelled)}
        elif job['action'] == 'comparison':
            from comparison_jobs import record_comparison_progress
            from zeta_export import export
            def progress(message):
                record_comparison_progress(store, payload['job'], message)
            result = export(Path(payload['folder']), payload['from'], payload['to'],
                            store.company(), progress, cancelled)
        elif job['action'] == 'download-month':
            from cash_audit import download_monthly_exports
            name, bundle = download_monthly_exports(store, cancelled=cancelled)
            result = {'filename': name, 'archive': base64.b64encode(bundle).decode('ascii')}
        else:
            raise ValueError('Tarea de Zeta desconocida.')
        reply = {'result': result}
    except Exception as error:
        reply = {'error': str(error)}
    Path(output).write_text(json.dumps(reply, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    work(*sys.argv[1:])
