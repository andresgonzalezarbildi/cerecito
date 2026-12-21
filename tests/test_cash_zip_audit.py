from datetime import date
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/backend'))
from cash_movements import approve_plan, import_movements, review_movements
from cash_zip_audit import audit_workbook
from workspace_store import Store


DAY = date(2026, 12, 8)


def excel(rows):
    workbook = Workbook()
    workbook.active.append([date(2026, 12, 1), 'al', date(2026, 12, 21)])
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
    def test_exports_only_issues_with_collapsed_groups_and_each_related_document(self):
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
                                        moneda='UYU', nombre='Proveedor', rut='000000000002', totales={'total': '80'}),
                         'payload': dict(cfe=dict(serie='A', numero='95', tipo='111', total='80', moneda='UYU'),
                                         proveedor={'nombre': 'Proveedor'})}]
            with patch.object(store, 'invoices', return_value=invoices), \
                 patch('cash_zip_audit.execution_events', return_value=[]):
                filename, content = audit_workbook(store, monthly_zip())
            self.assertEqual(filename, 'Control-Zeta-2026-12.xlsx')
            workbook = load_workbook(BytesIO(content))
            self.addCleanup(workbook.close)
            self.assertEqual(workbook.sheetnames, ['Caja', 'Banco', 'Compras', 'Recibos'])
            cash = workbook['Caja']
            self.assertTrue(cash.row_dimensions[4].collapsed)
            for row in (5, 6):
                self.assertTrue(cash.row_dimensions[row].hidden)
                self.assertEqual(cash.row_dimensions[row].outlineLevel, 1)
            self.assertEqual(cash['A4'].value, 'Posible duplicado')
            self.assertEqual([cash['H5'].value, cash['H6'].value],
                             ['Caja · Nº 12 · fila 3', 'Caja · Nº 13 · fila 4'])
            self.assertEqual(workbook['Banco']['A4'].value, 'Faltante')
            self.assertEqual(workbook['Banco']['F5'].value, 75)
            self.assertEqual(workbook['Compras']['A4'].value, 'Mal cargado')
            self.assertEqual(workbook['Compras']['F5'].value, 80)
            self.assertEqual(workbook['Compras']['K5'].value, 70)
            self.assertEqual(workbook['Recibos']['A4'].value, 'Mal cargado')
            self.assertEqual(workbook['Recibos']['H5'].value, 'Recibos · Nº 91 · fila 3')
            self.assertEqual(workbook['Recibos']['K5'].value, 120)
            with store.connect() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM cash_events WHERE action LIKE 'zip_audit%'").fetchone())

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
