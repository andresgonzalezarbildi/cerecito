"""Ejecuta trabajos de Caja y bancos en un Python que se puede detener."""
from dataclasses import dataclass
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

    def run(self, directory, action, payload):
        with TemporaryDirectory(prefix='cerecito-caja-') as folder:
            request = Path(folder) / 'pedido.json'
            result = Path(folder) / 'resultado.json'
            request.write_text(json.dumps({'action': action, 'payload': payload}), encoding='utf-8')
            with self._lock:
                if self._active is not None:
                    raise ValueError('Ya hay una tarea de Caja y bancos en curso.')
                process = subprocess.Popen(
                    [sys.executable, str(self._worker), str(directory), str(request), str(result)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                )
                task = self._active = ActiveCashTask(uuid4().hex, action, process)
            try:
                code = process.wait()
                with self._lock:
                    if task.cancelling:
                        return {'cancelled': True}
                if code != 0 or not result.is_file():
                    raise ValueError('El proceso de Caja y bancos se cerró. Revisá los resultados antes de reintentar.')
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
            try:
                task.process.terminate()
            except OSError:
                if task.process.poll() is None:
                    raise
                return False
            task.cancelling = True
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
    from workspace_store import Store

    job = json.loads(Path(request).read_text(encoding='utf-8'))
    payload = job['payload']
    try:
        store = Store(directory, recover_jobs=False)
        if job['action'] == 'execute':
            from cash_execution import execute_approved
            result = execute_approved(store, payload['ids'], payload.get('fee_ids', ()),
                                      payload.get('workbook_id'))
        elif job['action'] == 'audit':
            from cash_audit import audit_cash
            result = audit_cash(store)
        else:
            raise ValueError('Tarea de Caja y bancos desconocida.')
        reply = {'result': result}
    except Exception as error:
        reply = {'error': str(error)}
    Path(output).write_text(json.dumps(reply, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    work(*sys.argv[1:])
