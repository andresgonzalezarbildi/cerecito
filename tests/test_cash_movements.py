from datetime import date
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from openpyxl import Workbook
from openpyxl.styles import Color, PatternFill

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/backend'))
from cash_execution import execute_approved
from cash_movements import approve_plan, import_movements, review_movements
from workspace_store import Store


def cash_workbook(marked=False):
    workbook = Workbook()
    cash = workbook.active
    cash.title = 'Caja $'
    cash.append(['Fecha', 'Concepto', 'Debe', 'Haber', 'Saldo'])
    cash.append([date(2026, 12, 8), 'Egreso de caja', None, 100, 500])
    bank = workbook.create_sheet('Itau $')
    bank.append(['Fecha', 'Débito', 'Crédito', 'Saldo', 'Referencia'])
    bank.append([date(2026, 12, 8), 200, None, 300, 'Pago proveedor'])
    bank.append([date(2026, 12, 8), 30, None, 270, 'Otro egreso'])
    if marked:
        cash['C2'].fill = PatternFill('solid', fgColor='FFB6D7A8')
        bank['A2'].fill = PatternFill('solid', fgColor=Color(theme=6, tint=0.6))
        bank['B3'].fill = PatternFill('solid', fgColor='FFFFC7CE')
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


class CashMovementTests(unittest.TestCase):
    def test_reimported_green_marks_exclude_previously_approved_movements(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.configure({'rut': '000000000001'})
            store.import_catalog([
                {'kind': 'concept', 'code': 'C', 'name': 'Egresos'},
                {'kind': 'supplier', 'code': 'P', 'name': 'Proveedor', 'rut': '000000000002'},
            ])
            import_movements(store, 'caja.xlsx', cash_workbook())
            plans = {}
            for item in review_movements(store)['movements']:
                cash = item['sheet'] == 'Caja $'
                receipt = item['row'] == 2 and not cash
                plan = {
                    'id': item['id'], 'amount': item['amount'], 'currency': 'UYU',
                    'operation': 'cash' if cash else 'receipt' if receipt else 'bank',
                    'account': 'Caja Principal' if cash else 'ITAU CC Pesos',
                    'supplier': 'P', 'concept_code': 'C',
                }
                approve_plan(store, plan)
                plans[item['id']] = plan

            result = import_movements(store, 'caja-marcada.xlsx', cash_workbook(marked=True))
            self.assertEqual(result, {'inserted': 0, 'duplicates': 3, 'marked_green': 2})
            items = review_movements(store)['movements']
            self.assertEqual({item['concept'] for item in items if item['marked_green']},
                             {'Egreso de caja', 'Pago proveedor'})
            for item in items:
                if item['marked_green']:
                    with self.assertRaisesRegex(ValueError, 'marcado en verde'):
                        approve_plan(store, plans[item['id']])

            page = MagicMock(url='https://www.zetasoftware.com/')
            page.locator.return_value.inner_text.return_value = 'RUT: 000000000001'
            with patch('cash_execution.sync_playwright'), patch('cash_execution.connect_chrome'), \
                 patch('cash_execution.choose_page', return_value=page), \
                 patch('cash_execution.run_payment') as payment, \
                 patch('cash_execution.run_standalone') as standalone:
                self.assertTrue(execute_approved(store, list(plans))['completed'])
            payment.assert_not_called()
            standalone.assert_called_once()
            self.assertEqual(standalone.call_args.args[1]['description'], 'Otro egreso')
