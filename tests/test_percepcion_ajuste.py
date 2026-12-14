"""Línea adicional sin IVA por percepciones, retenciones y diferencias de pago."""
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/backend'))
from xml_source import parse_xml,preview_net_lines,SourceError
from workspace_store import Store
from cargar_lote import plan_for,allow_rounding
from test_ajustes_globales import document,COMPANY,SUPPLIER


def xml(retained='5',nf='0.13',*,pay=None,component=None,number=1):
    total=D('110')+D(retained)+D(nf) if pay is None else D(pay)
    items=[('2','100')]+([('6',nf)] if D(nf) else [])
    raw=document(items,[],{'2':'100'},{'2':'10'},pagar=str(total))
    raw=raw.replace(b'<NomItem>Producto 6</NomItem>',b'<NomItem>Redondeo</NomItem>')
    extra=f'<MntTotRetenido>{retained}</MntTotRetenido><MontoNF>{nf}</MontoNF><RetencPercep><CodRet>123</CodRet><ValRetPerc>{component or retained}</ValRetPerc></RetencPercep>'
    return raw.replace(b'</Totales>',extra.encode()+b'</Totales>').replace(b'<Nro>1</Nro>',f'<Nro>{number}</Nro>'.encode())


def plan(raw):
    s=parse_xml(raw)
    invoice={'clave':s['clave'],'proveedor':{'rut':SUPPLIER},'agruparPorIVA':True,
             'cfe':dict(s['totales'],**{key:s[key] for key in ('tipo','serie','numero','fecha','moneda')}),
             'lineas':[dict(line,origenes=[i],tipoDestino='article',codigoZeta='A',descripcionZeta='Alimentos')
                       for i,line in enumerate(s['lineas']) if line['indicadorIVA'] in {'1','2','3'}]}
    original=deepcopy(s)
    p=preview_net_lines(s,invoice,COMPANY,D('1'))
    assert s==original
    return p


class PerceptionAdjustmentTests(unittest.TestCase):
    def test_perception_and_rounding_add_one_zero_vat_line(self):
        p=plan(xml());self.assertEqual(len(p['lineas']),2)
        extra=p['lineas'][-1]
        self.assertEqual(extra['indicadorIVA'],'1');self.assertEqual(extra['ivaEsperado'],'0.00')
        self.assertEqual(extra['totalEsperado'],'5.13')
        self.assertEqual(p['totalesXML']['total'],'110')
        self.assertEqual(p['totalesZeta']['total'],'115.13')
        self.assertEqual(p['ajusteNoGravado']['retencionPercepcion'],'5.00')
        allow_rounding(p)

    def test_retention_subtracts_without_changing_original_vat(self):
        p=plan(xml(nf='0',pay='105'))
        self.assertEqual(p['lineas'][-1]['totalEsperado'],'-5.00')
        self.assertEqual(p['totalesZeta']['iva'],'10.00')
        self.assertEqual(p['totalesZeta']['total'],'105.00')
        allow_rounding(p)

    def test_small_perception_is_loaded_even_within_rounding_tolerance(self):
        self.assertEqual(plan(xml(retained='.01',nf='0'))['totalesZeta']['total'],'110.01')

    def test_unexplained_difference_and_mismatched_components_use_generic_adjustment(self):
        for raw,amount in [(xml(retained='0',nf='0',pay='115'),'5.00'),(xml(component='6'),'5.13'),(xml(nf='.13',pay='115.14'),'5.14')]:
            with self.subTest(raw=raw):
                p=plan(raw)
                self.assertEqual(p['ajusteNoGravado']['tipo'],'diferencia_importe_pagar')
                self.assertEqual(p['lineas'][-1]['totalEsperado'],amount)
                self.assertEqual(p['lineas'][-1]['ivaEsperado'],'0.00')
                allow_rounding(p)

    def test_large_non_billable_debt_is_not_silently_added(self):
        with self.assertRaises(SourceError):plan(xml(nf='500'))

    def test_empty_retention_container_is_harmless(self):
        raw=document([('2','100')],[],{'2':'100'},{'2':'10'})
        self.assertEqual(parse_xml(raw.replace(b'</Totales>',b'<RetencPercep/></Totales>'))['retencionesPercepciones'],[])

    def test_destination_persists_and_old_import_can_refresh_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            st=Store(Path(d));st.configure({'rut':COMPANY,'name':'Prueba','tolerance':'1'})
            st.import_catalog([{'kind':'supplier','code':'P','name':'Proveedor','rut':SUPPLIER},
                {'kind':'article','code':'A','name':'Alimentos','vat':'2'},
                {'kind':'article','code':'RET','name':'Percepciones','vat':'1'},
                {'kind':'article','code':'OTHER','name':'Otra cuenta sin IVA','vat':'1'}])
            raw=xml();st.import_documents('one.xml',raw);inv=st.invoices()[0]
            st.decide(inv['key'],{'supplier':'P','lines':{'0':{'kind':'article','code':'A'}}},learn_lines=True)
            inv=st.invoices()[0];self.assertEqual(inv['state'],'ready',inv['reasons'])
            self.assertEqual(inv['plan']['lineas'][-1]['codigoZeta'],'RET')
            st.decide(inv['key'],{'roundingDestination':{'kind':'article','code':'OTHER'}})
            with st.connect() as db:
                old=deepcopy(inv['source']);old['totales'].pop('retenido');old['totales'].pop('noFacturable');old.pop('retencionesPercepciones')
                import json
                db.execute('UPDATE invoices SET source=?',(json.dumps(old),))
            st.import_documents('one.xml',raw)
            inv=st.invoices()[0];self.assertEqual(inv['state'],'ready',inv['reasons'])
            self.assertEqual(inv['plan']['lineas'][-1]['codigoZeta'],'OTHER')
            with patch('cargar_lote.company_rut',return_value=COMPANY):_,p,_=plan_for(inv['payload'],parse_xml(raw))
            allow_rounding(p)
            st.import_documents('two.xml',xml(number=2))
            inv=Store(Path(d)).invoices()[0]
            self.assertEqual(inv['state'],'ready',inv['reasons'])
            self.assertEqual(inv['plan']['lineas'][-1]['codigoZeta'],'OTHER')


if __name__=='__main__':unittest.main()
