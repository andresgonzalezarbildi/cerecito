from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Color, PatternFill

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/backend'))
from cash_execution import execute_approved
from cash_movements import approve_plan, import_movements, marked_workbook, review_movements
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
    bank.append([date(2026, 12, 8), 30, None, 270, 'Egreso resaltado'])
    bank.append([date(2026, 12, 8), 25, None, 245, 'Otro egreso'])
    if marked:
        cash['C2'].fill = PatternFill('solid', fgColor='FFB6D7A8')
        bank['A2'].fill = PatternFill('solid', fgColor=Color(theme=6, tint=0.6))
        bank['B3'].fill = PatternFill('solid', fgColor='FFFFC7CE')
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def empty_reports(page, config, company, directory, start, end, operations):
    return {op: [] for op in operations}


class CashMovementTests(unittest.TestCase):
    def test_reimported_marks_exclude_previously_approved_movements(self):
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
            self.assertEqual(result, {'inserted': 0, 'duplicates': 4, 'marked_green': 2})
            items = review_movements(store)['movements']
            self.assertEqual({item['concept'] for item in items if item['marked_green']},
                             {'Egreso de caja', 'Pago proveedor'})
            for item in items:
                if item['colors']:
                    with self.assertRaisesRegex(ValueError, 'marcado con color'):
                        approve_plan(store, plans[item['id']])

            page = MagicMock(url='https://www.zetasoftware.com/')
            page.locator.return_value.inner_text.return_value = 'RUT: 000000000001'
            with patch('cash_execution.sync_playwright'), patch('cash_execution.connect_chrome'), \
                 patch('cash_execution.choose_page', return_value=page), \
                 patch('cash_preflight.load_reports', side_effect=empty_reports), \
                 patch('cash_execution.run_payment') as payment, \
                 patch('cash_execution.run_standalone') as standalone:
                self.assertTrue(execute_approved(store, list(plans))['completed'])
            payment.assert_not_called()
            standalone.assert_called_once()
            self.assertEqual(standalone.call_args.args[1]['description'], 'Otro egreso')

    def test_payments_and_pending_fees_use_the_same_zeta_session(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.configure({'rut': '000000000001'})
            store.import_catalog([
                {'kind': 'concept', 'code': 'GB', 'name': 'Gastos bancarios'},
                {'kind': 'supplier', 'code': 'P', 'name': 'Proveedor', 'rut': '000000000002'},
            ])
            workbook = Workbook()
            bank = workbook.active
            bank.title = 'Itau $'
            bank.append(['Fecha', 'Débito', 'Crédito', 'Saldo', 'Referencia'])
            day = date(2026, 12, 8)
            bank.append([day, 200, None, 300, 'Pago proveedor'])
            bank.append([day, 30, None, 270, 'Comisión'])
            bank.append([day, 40, None, 230, 'Comisión'])
            bank['B4'].fill = PatternFill('solid', fgColor='FFB6D7A8')
            output = BytesIO()
            workbook.save(output)
            import_movements(store, 'banco.xlsx', output.getvalue())
            items = {item['row']: item for item in review_movements(store)['movements']}
            payment_id, fee_id, marked_id = (items[row]['id'] for row in (2, 3, 4))
            approve_plan(store, {
                'id': payment_id, 'amount': '200', 'currency': 'UYU',
                'account': 'ITAU CC Pesos', 'supplier': 'P',
            })
            page = MagicMock(url='https://www.zetasoftware.com/')
            page.locator.return_value.inner_text.return_value = 'RUT: 000000000001'

            def finish_payment(active_page, details, item_id, suppliers, checkpoint, *args):
                checkpoint('verified', receipt_id='1')

            def finish_fee(active_page, details, item_id, concepts, checkpoint, *args):
                checkpoint('verified', document_id='2')

            with patch('cash_execution.sync_playwright'), patch('cash_execution.connect_chrome') as connect, \
                 patch('cash_execution.choose_page', return_value=page), \
                 patch('cash_preflight.load_reports', side_effect=empty_reports), \
                 patch('cash_execution.run_payment', side_effect=finish_payment) as payment, \
                 patch('cash_execution.run_standalone', side_effect=finish_fee) as standalone:
                result = execute_approved(store, [payment_id], [fee_id, marked_id])
                self.assertTrue(result['completed'])
                with self.assertRaisesRegex(ValueError, 'No hay pagos ni comisiones'):
                    execute_approved(store, [payment_id], [fee_id, marked_id])
            connect.assert_called_once()
            payment.assert_called_once()
            standalone.assert_called_once()
            self.assertEqual(payment.call_args.args[2], payment_id)
            self.assertEqual(standalone.call_args.args[2], fee_id)
            self.assertEqual(standalone.call_args.args[1]['concept_code'], 'GB')
            self.assertEqual(standalone.call_args.args[1]['amount'], '30.00')


    def test_marked_workbook_keeps_source_marks_and_excludes_historical_verifications(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            company = '000000000001'
            store.configure({'rut': company})
            import_movements(store, 'caja.xlsx', cash_workbook())
            old_items = {item['concept']: item['id'] for item in review_movements(store)['movements']}
            with store.connect() as db:
                db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'verified','{}')",
                           (company, old_items['Otro egreso']))
            workbook = load_workbook(BytesIO(cash_workbook(marked=True)))
            workbook['Itau $'].append([date(2026, 12, 8), 20, None, 225, 'Nuevo egreso'])
            content = BytesIO()
            workbook.save(content)
            import_movements(store, 'caja-nueva.xlsx', content.getvalue())
            items = {item['concept']: item['id'] for item in review_movements(store)['movements']}
            with store.connect() as db:
                for key in ('Pago proveedor', 'Egreso resaltado', 'Nuevo egreso'):
                    db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'verified','{}')",
                               (company, items[key]))
            name, content = marked_workbook(store)
            marked = load_workbook(BytesIO(content))['Itau $']
            self.assertEqual(name, 'caja-nueva - cargados.xlsx')
            self.assertEqual(marked['A2'].fill.fgColor.theme, 6)
            self.assertIsNone(marked['B2'].fill.patternType)
            self.assertEqual(marked['B3'].fill.fgColor.rgb, 'FFFFC7CE')
            self.assertIsNone(marked['B4'].fill.patternType)
            self.assertEqual(marked['B5'].fill.fgColor.rgb, 'FF9FC5E8')

    def test_only_latest_workbook_rows_are_current_and_unpainted_reimport_clears_marks(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.configure({'rut': '000000000001'})
            import_movements(store, 'antes.xlsx', cash_workbook(marked=True))
            workbook = load_workbook(BytesIO(cash_workbook()))
            del workbook['Caja $']
            bank = workbook['Itau $']
            bank.delete_rows(2)
            output = BytesIO()
            workbook.save(output)
            import_movements(store, 'actual.xlsx', output.getvalue())
            review = review_movements(store)
            self.assertEqual(review['workbook_filename'], 'actual.xlsx')
            current = {row['concept']: row for row in review['movements']}
            self.assertEqual(set(current), {'Egreso resaltado', 'Otro egreso'})
            self.assertEqual(current['Egreso resaltado']['row'], 2)
            self.assertEqual(current['Egreso resaltado']['colors'], [])

    def test_live_preflight_loads_only_eight_of_fifteen_equal_commissions(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            company = '000000000001'
            store.configure({'rut': company})
            store.import_catalog([{'kind': 'concept', 'code': 'GB', 'name': 'Gastos bancarios'}])
            workbook = Workbook()
            bank = workbook.active
            bank.title = 'Itau $'
            bank.append(['Fecha', 'Débito', 'Crédito', 'Saldo', 'Referencia'])
            for index in range(15):
                bank.append([date(2026, 12, 18), 78.98, None, 10000 - index * 78.98, 'Comisión'])
            output = BytesIO()
            workbook.save(output)
            import_movements(store, 'banco.xlsx', output.getvalue())
            movements = sorted(review_movements(store)['movements'], key=lambda item: item['row'])
            with store.connect() as db:
                for item in movements[:5]:
                    db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'verified','{}')",
                               (company, item['id']))
            existing = dict(date='2026-12-18', currency='UYU', amount=Decimal('78.98'),
                            identity='itau cc pesos', kind='egreso bancario')
            page = MagicMock(url='https://www.zetasoftware.com/')
            page.locator.return_value.inner_text.return_value = 'RUT: ' + company

            def save_fee(page, details, item_id, concepts, checkpoint, *args):
                checkpoint('verified', document_id=item_id)

            with patch('cash_execution.sync_playwright'), patch('cash_execution.connect_chrome'), \
                 patch('cash_execution.choose_page', return_value=page), \
                 patch('cash_preflight.load_reports', return_value={'bank': [existing] * 7}) as reports, \
                 patch('cash_execution.run_standalone', side_effect=save_fee) as save:
                result = execute_approved(store, [], [item['id'] for item in movements])
            self.assertEqual(result['loaded'], 8)
            self.assertEqual(result['preflight_excluded'], 2)
            self.assertEqual(save.call_count, 8)
            self.assertEqual([call.args[1]['fee_existing_limit'] for call in save.call_args_list],
                             list(range(7, 15)))
            reports.assert_called_once()
            self.assertEqual(reports.call_args.args[-1], ['bank'])

    def test_live_preflight_skips_existing_receipt_and_stops_when_reports_fail(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            company = '000000000001'
            store.configure({'rut': company})
            store.import_catalog([{'kind': 'supplier', 'code': 'P', 'name': 'Proveedor', 'rut': '000000000002'}])
            import_movements(store, 'caja.xlsx', cash_workbook())
            review = review_movements(store)
            item = next(row for row in review['movements'] if row['concept'] == 'Pago proveedor')
            approve_plan(store, {
                'id': item['id'], 'amount': '200', 'currency': 'UYU',
                'account': 'ITAU CC Pesos', 'supplier': 'P',
            })
            page = MagicMock(url='https://www.zetasoftware.com/')
            page.locator.return_value.inner_text.return_value = 'RUT: ' + company
            receipt = dict(date='2026-12-07', currency='UYU', amount=Decimal('200.00'),
                           identity='proveedor', kind='recibo de pago')
            with patch('cash_execution.sync_playwright'), patch('cash_execution.connect_chrome'), \
                 patch('cash_execution.choose_page', return_value=page), \
                 patch('cash_execution.run_payment') as payment:
                def reports(*args):
                    return {op: [receipt] if op == 'receipt' else [] for op in args[-1]}

                with patch('cash_preflight.load_reports', side_effect=reports):
                    result = execute_approved(store, [item['id']], workbook_id=review['workbook_id'])
                self.assertEqual(result['preflight_excluded'], 1)
                with patch('cash_preflight.load_reports', side_effect=ValueError('No se pudo cotejar Banco')):
                    with self.assertRaisesRegex(ValueError, 'No se pudo cotejar'):
                        execute_approved(store, [item['id']], workbook_id=review['workbook_id'])
                payment.assert_not_called()


    def test_receipt_export_failure_does_not_block_verified_fee(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.configure({'rut': '000000000001'})
            store.import_catalog([
                {'kind': 'concept', 'code': 'GB', 'name': 'Gastos bancarios'},
                {'kind': 'supplier', 'code': 'P', 'name': 'Proveedor', 'rut': '000000000002'},
            ])
            book = load_workbook(BytesIO(cash_workbook()))
            book['Itau $'].append([date(2026, 12, 8), 78.98, None, 166.02, 'Comisión'])
            data = BytesIO()
            book.save(data)
            import_movements(store, 'banco.xlsx', data.getvalue())
            items = {item['concept']: item for item in review_movements(store)['movements']}
            payment = items['Pago proveedor']['id']
            fee = items['Comisión']['id']
            approve_plan(store, {'id': payment, 'supplier': 'P', 'amount': '200', 'currency': 'UYU',
                                 'account': 'ITAU CC Pesos'})

            def reports(*args):
                if args[-1] == ['bank']:
                    return {'bank': []}
                raise ValueError('Recibos. Zeta mantuvo un filtro de búsqueda.')

            def save_fee(page, details, item_id, concepts, checkpoint, *args):
                checkpoint('verified', document_id=item_id)

            page = MagicMock(url='https://www.zetasoftware.com/')
            with patch('cash_execution.sync_playwright'), patch('cash_execution.connect_chrome'), \
                 patch('cash_execution.choose_page', return_value=page), \
                 patch('cash_preflight.load_reports', side_effect=reports), \
                 patch('cash_execution.run_standalone', side_effect=save_fee) as standalone, \
                 patch('cash_execution.run_payment') as save_payment:
                result = execute_approved(store, [payment], [fee])
            self.assertEqual(result['loaded'], 1)
            self.assertEqual(result['preflight_excluded'], 1)
            standalone.assert_called_once()
            save_payment.assert_not_called()

    def test_live_preflight_resumes_owned_receipt_with_missing_bank_debit(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            company = '000000000001'
            store.configure({'rut': company})
            store.import_catalog([{'kind': 'supplier', 'code': 'P', 'name': 'Proveedor', 'rut': '000000000002'}])
            import_movements(store, 'caja.xlsx', cash_workbook())
            row = next(item for item in review_movements(store)['movements'] if item['concept'] == 'Pago proveedor')
            approve_plan(store, {'id': row['id'], 'supplier': 'P', 'amount': '200', 'currency': 'UYU',
                                 'account': 'ITAU CC Pesos'})
            with store.connect() as db:
                db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'receipt_saved',?)",
                           (company, row['id'], '{"receipt_id":"123"}'))

            def reports(*args):
                result = empty_reports(*args)
                if 'receipt' in result:
                    result['receipt'] = [dict(date=row['date'], currency='UYU', amount=Decimal('200'),
                                              identity='proveedor', kind='recibo de pago')]
                return result

            page = MagicMock(url='https://www.zetasoftware.com/')
            with patch('cash_execution.sync_playwright'), patch('cash_execution.connect_chrome'), \
                 patch('cash_execution.choose_page', return_value=page), \
                 patch('cash_preflight.load_reports', side_effect=reports), \
                 patch('cash_execution.run_payment') as resume:
                result = execute_approved(store, [row['id']])
            self.assertEqual(result['preflight_excluded'], 0)
            resume.assert_called_once()
            self.assertEqual(resume.call_args.args[-2:], ('receipt_saved', '123'))
