"""Indicadores futuros: elección persistente, origen inmutable y carga automática."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/backend'))
from xml_source import parse_xml,preview_net_lines,apply_tax_treatments,SourceError
from workspace_store import Store
from cargar_lote import plan_for,allow_rounding
from test_ajustes_globales import document,COMPANY,SUPPLIER


class VatTreatmentTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.directory=Path(temp.name);self.store=Store(self.directory)
        self.store.configure({'rut':COMPANY,'name':'Prueba','tolerance':'1'})
        self.store.import_catalog([{'kind':'supplier','code':'P1','name':'Proveedor','rut':SUPPLIER},
            {'kind':'article','code':'A0','name':'Compras sin IVA','vat':'1'},
            {'kind':'article','code':'A10','name':'Compras 10%','vat':'2'},
            {'kind':'article','code':'A22','name':'Compras 22%','vat':'3'}])

    def import_doc(self,indicator='16',rate='1',number=1):
        tax={'1':{},'2':{'2':'10'},'3':{'3':'22'}}[rate]
        raw=document([(indicator,'100')],[],{rate:'100'},tax).replace(b'<Nro>1</Nro>',f'<Nro>{number}</Nro>'.encode())
        self.store.import_documents('factura.xml',raw)
        return raw,self.store.invoices()[0]

    def test_unknown_indicator_needs_choice_instead_of_manual_load(self):
        _,inv=self.import_doc()
        self.assertEqual(inv['state'],'needs_review')
        self.assertTrue(inv['can_precheck'])
        self.assertIn('Elegí IVA 0%', ' '.join(inv['reasons']))

    def test_choice_saves_restarts_learns_and_makes_next_invoice_ready(self):
        raw,inv=self.import_doc();key=inv['key'];original=deepcopy(inv['source'])
        self.store.decide(key,{'vatTreatments':{'16':'1'}})
        self.store.decide(key,{'supplier':'P1','lines':{'0':{'kind':'article','code':'A0'}}},learn_lines=True)
        inv=Store(self.directory).invoices()[0]
        self.assertEqual(inv['source'],original)
        self.assertEqual(inv['source']['lineas'][0]['indicadorIVA'],'16')
        self.assertEqual(inv['state'],'ready',inv['reasons'])
        self.assertEqual(inv['payload']['tratamientosIVA'],{'16':'1'})
        self.assertEqual(inv['payload']['lineas'][0]['indicadorIVA'],'1')
        self.assertEqual(inv['plan']['lineas'][0]['ivaEsperado'],'0.00')
        with patch('cargar_lote.company_rut',return_value=COMPANY):
            _,plan,_=plan_for(inv['payload'],parse_xml(raw))
        self.assertEqual(allow_rounding(plan)['totalesXML']['total'],'100')
        _,next_inv=self.import_doc(number=2)
        self.assertEqual(next_inv['state'],'ready',next_inv['reasons'])
        self.assertEqual(next_inv['payload']['lineas'][0]['codigoZeta'],'A0')

    def test_future_indicators_can_be_mapped_to_10_or_22(self):
        for indicator,rate,code in [('98','2','A10'),('99','3','A22')]:
            with self.subTest(indicator=indicator):
                _,inv=self.import_doc(indicator,rate,int(indicator))
                self.store.decide(inv['key'],{'vatTreatments':{indicator:rate},'supplier':'P1','lines':{'0':{'kind':'article','code':code}}})
                current=self.store.invoices()[0]
                self.assertEqual(current['state'],'ready',current['reasons'])
                self.assertEqual(current['plan']['lineas'][0]['indicadorIVA'],rate)

    def test_inconsistent_rate_stays_reviewable_without_manual_classification(self):
        _,inv=self.import_doc()
        self.store.decide(inv['key'],{'vatTreatments':{'16':'3'},'supplier':'P1','lines':{'0':{'kind':'article','code':'A22'}}})
        current=self.store.invoices()[0]
        self.assertEqual(current['state'],'needs_review')
        self.assertIsNone(current['plan'])
        self.assertTrue(any('XML' in reason for reason in current['reasons']))

    def test_known_rates_and_non_billable_indicators_cannot_be_reinterpreted(self):
        _,inv=self.import_doc()
        for indicator in ['1','2','3','5','6','7','11','12']:
            with self.subTest(indicator=indicator),self.assertRaises(ValueError):
                self.store.decide(inv['key'],{'vatTreatments':{indicator:'1'}})
        for bad in ['0','22',None,{},False]:
            with self.subTest(value=bad),self.assertRaises(ValueError):
                self.store.decide(inv['key'],{'vatTreatments':{'16':bad}})

    def test_choice_can_be_changed_or_removed(self):
        _,inv=self.import_doc();key=inv['key']
        self.store.decide(key,{'vatTreatments':{'16':'1'}})
        self.assertEqual(self.store.invoices()[0]['tax_treatments']['16'],'1')
        self.store.decide(key,{'vatTreatments':{'16':''}})
        inv=self.store.invoices()[0]
        self.assertNotIn('16',inv['tax_treatments'])
        self.assertEqual(inv['state'],'needs_review')

    def test_company_scope(self):
        _,inv=self.import_doc()
        self.store.decide(inv['key'],{'vatTreatments':{'16':'1'}})
        settings=self.store.settings()
        self.assertEqual(settings['vat_treatments:'+COMPANY],{'16':'1'})
        self.assertNotIn('vat_treatments:000000000099',settings)
        self.store.configure({'rut':'000000000099','name':'Otra empresa','tolerance':'1'})
        other=document([('16','100')],[],{'1':'100'},{}).replace(COMPANY.encode(),b'000000000099')
        self.store.import_documents('other.xml',other)
        self.assertEqual(self.store.invoices()[0]['tax_treatments'],{})
        self.assertEqual(self.store.invoices()[0]['state'],'needs_review')

    def test_alternate_gross_marker_is_equivalent_when_everything_is_zero_vat(self):
        raw=document([('16','100')],[],{'1':'100'},{},bruto='2')
        self.store.import_documents('zero-vat.xml',raw)
        inv=self.store.invoices()[0]
        self.store.decide(inv['key'],{'vatTreatments':{'16':'1'},'supplier':'P1','lines':{'0':{'kind':'article','code':'A0'}}})
        inv=self.store.invoices()[0]
        self.assertEqual(inv['state'],'ready',inv['reasons'])
        self.assertEqual(inv['source']['mntBruto'],'2')
        self.assertEqual(inv['plan']['mntBrutoOriginal'],'2')
        self.assertEqual(inv['plan']['lineas'][0]['totalEsperado'],'100.00')

    def test_mixed_standard_and_mapped_vat_groups_preserve_original_source(self):
        raw=document([('16','100'),('3','200')],[],{'1':'100','3':'200'},{'3':'44'})
        source=parse_xml(raw);original=deepcopy(source)
        converted=apply_tax_treatments(source,{'16':'1'})
        self.assertEqual(source,original)
        self.assertEqual(converted['sha256CFE'],source['sha256CFE'])
        self.assertEqual(converted['lineas'][0]['indicadorIVAOriginal'],'16')
        self.store.import_documents('mixed.xml',raw)
        inv=self.store.invoices()[0]
        self.store.decide(inv['key'],{'vatTreatments':{'16':'1'},'supplier':'P1','lines':{'0':{'kind':'article','code':'A0'},'1':{'kind':'article','code':'A22'}}})
        plan=self.store.invoices()[0]['plan']
        self.assertEqual([line['indicadorIVA'] for line in plan['lineas']],['1','3'])
        self.assertEqual(plan['totalesXML']['total'],'344')


if __name__=='__main__':unittest.main()
