"""Corte de junio y consultas de menos de un año, incluso con XML antiguos."""
from datetime import date, datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/backend'))
from search_scope import search_window, search_period, invoice_search_period, limit_search_period
from zeta_export import period
from workspace_store import Store
from test_workflow import xml, COMPANY


class JunePeriodTests(unittest.TestCase):
    def test_current_search_starts_june_first(self):
        self.assertEqual(search_period(date(2026,11,23)),('01/06/26','23/11/26'))

    def test_old_xml_never_expands_export(self):
        invoices=[{'source':{'fecha':d}} for d in ['2025-12-20','2026-01-20','2026-11-20']]
        self.assertEqual(period(invoices,date(2026,11,23)),('2026-06-01','2026-11-23'))
        self.assertEqual(limit_search_period('01/01/25','23/11/26'),('01/06/26','23/11/26'))

    def test_boundary_before_june_is_not_searched(self):
        with patch('search_scope.search_years',return_value=[2026]):
            self.assertEqual(invoice_search_period('2026-06-01',today=date(2026,11,23)),('01/06/26','23/11/26'))
            with self.assertRaisesRegex(ValueError,'fuera del período'):
                invoice_search_period('2026-05-31',today=date(2026,11,23))

    def test_later_queries_never_exceed_one_year(self):
        start,end=search_window(date(2028,2,29))
        self.assertLessEqual((end-start).days,364)
        self.assertGreaterEqual(start,date(2026,6,1))
        start,end=limit_search_period('01/06/26','29/02/28')
        parse=lambda v:datetime.strptime(v,'%d/%m/%y').date()
        self.assertLessEqual((parse(end)-parse(start)).days,364)

    def test_store_omits_old_invoices_without_duplicate_search(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory));store.configure({'rut':COMPANY,'name':'Prueba','tolerance':'1'})
            store.import_documents('old.xml',xml().replace(b'2026-10-01',b'2026-05-31'))
            inv=store.invoices()[0]
            self.assertEqual(inv['state'],'skipped')
            self.assertFalse(inv['can_precheck'])
            self.assertIn('01/06/2026',' '.join(inv['reasons']))


if __name__=='__main__':unittest.main()
