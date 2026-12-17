from datetime import date
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook
from openpyxl.styles import PatternFill

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/backend'))
from cash_movements import approve_plan, import_movements, review_movements
from cash_zip_audit import audit_zip, decide_zip_issue
from workspace_store import Store


DAY = date(2026, 12, 8)


def excel(rows):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def monthly_zip():
    output = BytesIO()
    with ZipFile(output, 'w') as archive:
        archive.writestr('Compras-2026-12.xlsx', excel([
            ['Fecha', 'Comprobante', 'Nº', 'Proveedor', 'Moneda', 'Total'],
            [DAY, 'Factura compra crédito', 95, 'Proveedor', 'UYU', 70],
        ]))
        archive.writestr('Recibos-2026-12.xlsx', excel([
            ['Fecha', 'Comprobante', 'Nº', 'Proveedor', 'Moneda', 'Total'],
            [DAY, 'Recibo de pago', 91, 'Proveedor', 'UYU', 120],
        ]))
        archive.writestr('Caja-2026-12.xlsx', excel([
            ['Fecha', 'Comprobante', 'Nº', 'Concepto', 'Moneda', 'Total'],
            [DAY, 'Egreso de caja', 12, 'Ajuste', 'UYU', 50],
            [DAY, 'Egreso de caja', 13, 'Ajuste', 'UYU', 50],
        ]))
        archive.writestr('Banco-2026-12.xlsx', excel([
            ['Fecha', 'Comprobante', 'Nº', 'Nº Cuenta', 'Moneda', 'Total'],
        ]))
    return output.getvalue()


class CashZipAuditTests(unittest.TestCase):
    def test_crosschecks_and_keeps_user_decisions_for_the_same_zip(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.configure({'rut': '000000000001'})
            store.import_catalog([
                {'kind': 'supplier', 'code': 'P', 'name': 'Proveedor', 'rut': '000000000002'},
                {'kind': 'concept', 'code': 'C', 'name': 'Ajuste'},
            ])
            import_movements(store, 'caja.xlsx', self.cash_source())
            movements = {item['row']: item for item in review_movements(store)['movements']}
            approve_plan(store, {'id': movements[2]['id'], 'supplier': 'P', 'currency': 'UYU',
                                 'amount': '100', 'account': 'Caja Principal'})
            approve_plan(store, {'id': movements[3]['id'], 'operation': 'bank', 'concept_code': 'C',
                                 'currency': 'UYU', 'amount': '75', 'account': 'ITAU CC Pesos'})
            invoices = [{'key': 'invoice', 'state': 'ready',
                         'source': dict(fecha=DAY.isoformat(), serie='A', numero='95', tipo='111',
                                        moneda='UYU', nombre='Proveedor', totales={'total': '80'}),
                         'payload': dict(cfe=dict(serie='A', numero='95', tipo='111', total='80', moneda='UYU'),
                                         proveedor={'nombre': 'Proveedor'})}]
            with patch.object(store, 'invoices', return_value=invoices), patch('cash_zip_audit.date', wraps=date) as clock:
                clock.today.return_value = DAY
                initial = audit_zip(store, monthly_zip_bytes := monthly_zip())
                rows = {row['key']: row for row in initial['rows']}
                wrong_receipt = rows['cash:' + movements[2]['id']]
                pending_bank = rows['cash:' + movements[3]['id']]
                green = rows['cash:' + movements[4]['id']]
                self.assertEqual(wrong_receipt['status'], 'Mal cargado')
                self.assertEqual(wrong_receipt['documents'], ['Nº 91 · fila 2'])
                self.assertEqual(pending_bank['status'], 'Faltante')
                self.assertEqual(green['status'], 'Revisar')
                self.assertNotIn('expected_movement', green)
                self.assertEqual(rows['purchase:invoice']['status'], 'Mal cargado')
                self.assertTrue(any(row['status'] == 'Posible duplicado' for row in rows.values()))
                decide_zip_issue(store, initial['audit_id'], wrong_receipt['key'], 'leave')
                again = audit_zip(store, monthly_zip_bytes)
                self.assertEqual(again['decisions'], {wrong_receipt['key']: 'leave'})
                with self.assertRaisesRegex(ValueError, 'Revisá el comprobante'):
                    decide_zip_issue(store, initial['audit_id'], wrong_receipt['key'], 'load')
                with patch('cash_zip_audit.execute_approved', return_value={'completed':True}) as execute:
                    with self.assertRaisesRegex(ValueError, 'pendiente de verificar'):
                        decide_zip_issue(store, initial['audit_id'], pending_bank['key'], 'load')
                    execute.assert_called_once_with(store, [movements[3]['id']],
                                                    expected_movement=pending_bank['expected_movement'])

    @staticmethod
    def cash_source():
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Itau $'
        sheet.append(['Fecha', 'Débito', 'Crédito', 'Saldo', 'Referencia'])
        sheet.append([DAY, 100, None, 200, 'Pago proveedor'])
        sheet.append([DAY, 75, None, 125, 'Ajuste'])
        sheet.append([DAY, 25, None, 100, 'Marcado'])
        sheet['B4'].fill = PatternFill('solid', fgColor='FFB6D7A8')
        output = BytesIO()
        workbook.save(output)
        return output.getvalue()
