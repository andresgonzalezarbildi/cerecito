"""Descuentos y recargos globales: bases, IVA, redondeo y estado del flujo."""
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/backend'))
from xml_source import parse_xml, preview_net_lines, SourceError
from workspace_store import Store

COMPANY='000000000001'
SUPPLIER='000000000002'


def document(items, adjustments, bases, taxes, *, pagar=None, bruto='0'):
    total=sum(map(D,bases.values()),D(0))+sum(map(D,taxes.values()),D(0))
    fiscal=''.join('<'+tag+'>'+str(value)+'</'+tag+'>' for tag,value in [
        ('MntNoGrv',bases.get('1','0')),('MntNetoIvaTasaMin',bases.get('2','0')),
        ('MntNetoIVATasaBasica',bases.get('3','0')),('MntIVATasaMin',taxes.get('2','0')),
        ('MntIVATasaBasica',taxes.get('3','0')),('MntTotal',total),('MntPagar',pagar or total)])
    detail=''.join(f'<Item><NroLinDet>{i+1}</NroLinDet><IndFact>{vat}</IndFact><NomItem>Producto {vat}</NomItem><MontoItem>{amount}</MontoItem><Cantidad>1</Cantidad></Item>' for i,(vat,amount) in enumerate(items))
    globals=''.join(f'<DRG_Item><NroLinDR>{i+1}</NroLinDR><TpoMovDR>{mov}</TpoMovDR><TpoDR>{kind}</TpoDR><ValorDR>{amount}</ValorDR>'+ (f'<IndFactDR>{vat}</IndFactDR>' if vat else '') +'</DRG_Item>' for i,(mov,kind,amount,vat) in enumerate(adjustments))
    return f'<CFE><eFact><Encabezado><IdDoc><TipoCFE>111</TipoCFE><Serie>A</Serie><Nro>1</Nro><FchEmis>2026-11-20</FchEmis><MntBruto>{bruto}</MntBruto><FmaPago>2</FmaPago></IdDoc><Emisor><RUCEmisor>{SUPPLIER}</RUCEmisor><RznSoc>Proveedor</RznSoc></Emisor><Receptor><DocRecep>{COMPANY}</DocRecep></Receptor><Totales><TpoMoneda>UYU</TpoMoneda>{fiscal}</Totales></Encabezado><Detalle>{detail}</Detalle><DscRcgGlobal>{globals}</DscRcgGlobal></eFact></CFE>'.encode()


def make_plan(raw):
    source=parse_xml(raw)
    invoice={'clave':source['clave'],'cfe':dict(source['totales'],**{k:source[k] for k in ('tipo','serie','numero','fecha','moneda')}),'proveedor':{'rut':SUPPLIER},'agruparPorIVA':True,
             'lineas':[dict(line,origenes=[i],tipoDestino='article',codigoZeta='A'+line['indicadorIVA'],descripcionZeta='Alimentos') for i,line in enumerate(source['lineas'])]}
    original=deepcopy(source)
    plan=preview_net_lines(source,invoice,COMPANY,D('1'))
    assert source==original
    return source,plan


class GlobalAdjustmentsTests(unittest.TestCase):
    def test_fixed_discount_distributed_between_rates(self):
        raw=document([('2','100'),('3','200')],[('D','1','30','')],{'2':'90','3':'180'},{'2':'9','3':'39.60'})
        _,plan=make_plan(raw)
        self.assertEqual([l['baseEsperada'] for l in plan['lineas']],['90.00','180.00'])
        self.assertEqual(sum(D(l['totalEsperado']) for l in plan['lineas']),D('318.60'))

    def test_percent_discount_and_surcharge(self):
        for mov,bases,taxes,total in [('D',{'2':'90','3':'180'},{'2':'9','3':'39.6'},'318.60'),('R',{'2':'110','3':'220'},{'2':'11','3':'48.4'},'389.40')]:
            with self.subTest(mov=mov):
                _,plan=make_plan(document([('2','100'),('3','200')],[(mov,'2','10','')],bases,taxes))
                self.assertEqual(sum(D(l['totalEsperado']) for l in plan['lineas']),D(total))

    def test_adjustment_only_affects_declared_vat(self):
        _,plan=make_plan(document([('2','100'),('3','200')],[('D','1','20','3')],{'2':'100','3':'180'},{'2':'10','3':'39.6'}))
        self.assertEqual([l['baseEsperada'] for l in plan['lineas']],['100.00','180.00'])

    def test_gross_amount_discount(self):
        _,plan=make_plan(document([('1','100'),('3','244')],[('D','1','12.2','3')],{'1':'100','3':'190'},{'3':'41.8'},bruto='1'))
        self.assertEqual(plan['lineas'][1]['baseEsperada'],'190.00')

    def test_exempt_discount(self):
        _,plan=make_plan(document([('1','304.2')],[('D','1','30.42','1')],{'1':'273.78'},{}))
        self.assertEqual(plan['lineas'][0]['totalEsperado'],'273.78')

    def test_global_rounding_matches_payable_exactly(self):
        _,plan=make_plan(document([('3','100')],[('R','1','.09','6')],{'3':'100'},{'3':'22'},pagar='122.09'))
        self.assertEqual(plan['totalesZeta']['total'],'122.09')
        self.assertEqual(sum(D(l['totalEsperado']) for l in plan['lineas']),D('122.09'))
        self.assertEqual(plan['lineas'][-1]['ivaZeta'],'1')

    def test_signed_nonbillable_discount_is_not_doubly_negated(self):
        for base,tax,pay,delta in [('14100.01','3102.00','17202.00','-0.01'),
                                    ('21150.02','4653.00','25803.00','-0.02')]:
            for xml_value in (delta,delta[1:]):
                with self.subTest(base=base,xml_value=xml_value):
                    raw=document([('3',base)],[('D','1',xml_value,'7')],{'3':base},{'3':tax},pagar=pay)
                    source,plan=make_plan(raw)
                    self.assertEqual(source['descuentosRecargosGlobales'][0]['valor'],xml_value)
                    self.assertEqual(plan['totalesZeta']['total'],pay)
                    self.assertEqual(plan['totalesZeta']['iva'],tax)
                    self.assertEqual(plan['lineas'][0]['baseEsperada'],base)
                    self.assertEqual(plan['lineas'][-1]['totalEsperado'],delta)
                    self.assertEqual(plan['lineas'][-1]['ivaZeta'],'1')
                    self.assertEqual(plan['lineas'][-1]['ivaEsperado'],'0.00')
                    self.assertEqual(len(plan['lineas']),2)
                    self.assertEqual(plan['ajusteRedondeo']['ajustesGlobales'][0]['valor'],xml_value)

    def test_other_negative_global_adjustments_remain_invalid(self):
        for adjustment in [('D','1','-0.01','3'),('R','1','-0.01','6'),('D','2','-0.01','7')]:
            with self.subTest(adjustment=adjustment),self.assertRaisesRegex(SourceError,'movimiento, tipo o valor inválido'):
                make_plan(document([('3','100')],[adjustment],{'3':'100'},{'3':'22'},pagar='121.99'))

    def test_fiscal_discount_plus_global_rounding(self):
        _,plan=make_plan(document([('3','100')],[('D','1','10','3'),('R','1','.20','6')],{'3':'90'},{'3':'19.8'},pagar='110'))
        self.assertEqual(plan['totalesZeta']['total'],'110.00')

    def test_generic_payable_difference_preserves_fiscal_vat(self):
        for pay,delta in [('127.35','5.35'),('117.20','-4.80'),('122.01','0.01')]:
            with self.subTest(pay=pay):
                source,plan=make_plan(document([('3','100')],[],{'3':'100'},{'3':'22'},pagar=pay))
                self.assertEqual(plan['totalesXML']['total'],'122')
                self.assertEqual(plan['totalesZeta']['total'],pay)
                self.assertEqual(plan['totalesZeta']['iva'],'22.00')
                self.assertEqual(plan['ajusteNoGravado']['tipo'],'diferencia_importe_pagar')
                self.assertEqual(len(plan['lineas']),2)
                line=plan['lineas'][-1]
                self.assertEqual(line['ivaZeta'],'1')
                self.assertEqual(line['ivaEsperado'],'0.00')
                self.assertEqual(line['totalEsperado'],delta)
                self.assertEqual(sum(D(l['totalEsperado']) for l in plan['lineas']),D(pay))

    def test_generic_difference_store_ready_and_editable(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory));store.configure({'rut':COMPANY,'name':'Prueba','tolerance':'1'})
            store.import_catalog([{'kind':'supplier','code':'P1','name':'Proveedor','rut':SUPPLIER},
                {'kind':'article','code':'A3','name':'Producto 3','vat':'3'},
                {'kind':'article','code':'AJ','name':'Diferencia importe a pagar','vat':'1'},
                {'kind':'article','code':'OT','name':'Otro exento','vat':'1'}])
            store.import_documents('pay.xml',document([('3','100')],[],{'3':'100'},{'3':'22'},pagar='127.35'))
            inv=store.invoices()[0]
            store.decide(inv['key'],{'supplier':'P1','groupByVat':False,'roundingMode':'ignore','lines':{'0':{'kind':'article','code':'A3'}}})
            inv=store.invoices()[0]
            self.assertEqual(inv['state'],'ready',inv['reasons'])
            self.assertEqual(inv['rounding_mode'],'load')
            self.assertEqual(inv['plan']['lineas'][-1]['codigoZeta'],'AJ')
            self.assertTrue(inv['payload']['agruparPorIVA'])
            store.decide(inv['key'],{'roundingDestination':{'kind':'article','code':'OT'}})
            inv=store.invoices()[0]
            self.assertEqual(inv['state'],'ready',inv['reasons'])
            self.assertEqual(inv['plan']['lineas'][-1]['codigoZeta'],'OT')

    def test_inconsistent_adjustment_is_not_hidden_by_tolerance(self):
        with self.assertRaisesRegex(SourceError,'no reproducen'):
            make_plan(document([('3','100')],[('D','1','10','3')],{'3':'95'},{'3':'20.9'}))

    def test_target_vat_must_exist(self):
        with self.assertRaisesRegex(SourceError,'grupo de IVA'):
            make_plan(document([('3','100')],[('D','1','10','2')],{'3':'100'},{'3':'22'}))

    def test_store_ready_and_reimport_updates_old_global_metadata(self):
        raw=document([('3','100')],[('D','1','10','3')],{'3':'90'},{'3':'19.8'})
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory));store.configure({'rut':COMPANY,'name':'Prueba','tolerance':'1'})
            store.import_catalog([{'kind':'supplier','code':'P1','name':'Proveedor','rut':SUPPLIER},{'kind':'article','code':'A3','name':'Producto 3','vat':'3'}])
            store.import_documents('global.xml',raw)
            inv=store.invoices()[0]
            store.decide(inv['key'],{'supplier':'P1','lines':{'0':{'kind':'article','code':'A3'}}})
            inv=store.invoices()[0]
            self.assertEqual(inv['state'],'ready',inv['reasons'])
            self.assertEqual(inv['plan']['lineas'][0]['totalEsperado'],'109.80')
            with store.connect() as db:
                source=deepcopy(inv['source']);source.pop('descuentosRecargosGlobales')
                import json
                db.execute('UPDATE invoices SET source=?',(json.dumps(source),))
            store.import_documents('global.xml',raw)
            self.assertEqual(len(store.invoices()),1)
            self.assertEqual(store.invoices()[0]['state'],'ready')


if __name__=='__main__':unittest.main()
