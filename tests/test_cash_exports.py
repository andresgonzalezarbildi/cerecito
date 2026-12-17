from datetime import date
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, call, patch
from zipfile import ZipFile

from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/backend'))
from cash_audit import BANK_LIST, CASH_LIST, HOST, PURCHASES, RECEIPTS, download_monthly_exports
from workspace_store import Store


class CashExportTests(unittest.TestCase):
    def test_downloads_four_original_reports_for_entire_month_in_one_session(self):
        reports = {
            RECEIPTS: ('Recibos', 'Proveedor'),
            CASH_LIST: ('Caja', 'Concepto'),
            BANK_LIST: ('Banco', 'Nº Cuenta'),
            PURCHASES: ('Compras', 'Proveedor'),
        }
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.configure({'rut': '000000000001'})
            (store.directory / 'salida').mkdir()
            page = MagicMock(url=HOST + RECEIPTS)
            page.locator.return_value.inner_text.return_value = 'RUT: 000000000001'
            page.goto.side_effect = lambda url, **kwargs: setattr(page, 'url', url)
            downloaded = {}

            def download(active_page, folder, cancelled, *, timeout):
                self.assertIs(active_page, page)
                label, column = reports[page.url.removeprefix(HOST)]
                workbook = Workbook()
                workbook.active.append(['Fecha', 'Comprobante', 'Nº', column, 'Moneda', 'Total'])
                workbook.active.append([date(2028, 2, 29), 'Egreso', 1, 'Prueba', 'UYU', 100])
                filename = Path(folder) / f'{label}.xlsx'
                workbook.save(filename)
                downloaded[f'{label}-2028-02.xlsx'] = filename.read_bytes()
                return filename

            with patch('cash_audit.date', wraps=date) as current_date, \
                 patch('cash_audit.sync_playwright'), \
                 patch('cash_audit.connect_chrome') as connect, \
                 patch('cash_audit.choose_page', return_value=page), \
                 patch('cash_audit.prepare_session') as prepare, \
                 patch('cash_audit.apply_export_filters') as filters, \
                 patch('cash_audit.download_excel', side_effect=download) as export:
                current_date.today.return_value = date(2028, 2, 15)
                filename, content = download_monthly_exports(store)

            self.assertEqual(filename, 'Zeta-2028-02.zip')
            self.assertEqual(filters.call_args_list, [call(page, '01/02/28', '29/02/28')] * 4)
            self.assertEqual(export.call_count, 4)
            connect.assert_called_once()
            prepare.assert_not_called()
            self.assertEqual(page.goto.call_count, 3)
            with ZipFile(BytesIO(content)) as bundle:
                self.assertEqual(set(bundle.namelist()), {f'{label}-2028-02.xlsx' for label, _ in reports.values()})
                self.assertEqual({name: bundle.read(name) for name in bundle.namelist()}, downloaded)
