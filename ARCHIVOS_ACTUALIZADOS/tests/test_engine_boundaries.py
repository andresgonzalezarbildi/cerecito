"""Exercise guarded Zeta reads and fiscal selectors against simulated pages."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from contextlib import nullcontext

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/backend'))
import cargar_lote
from decimal import Decimal


class EngineBoundaryTests(unittest.TestCase):
    def setUp(self):
        period=patch.object(cargar_lote,'invoice_search_period',return_value=('01/06/26','12/10/26'))
        period.start()
        self.addCleanup(period.stop)
    def test_confirmation_records_invoice_identity_before_single_submit(self):
        import zeta_compras
        page=MagicMock()
        page.locator.return_value.count.return_value=1
        state={'clave':'supplier|111|A|1','plan':{}}
        with patch.object(zeta_compras,'wait_value'),patch.object(zeta_compras,'save_state'),patch.object(zeta_compras,'append_ledger') as ledger:
            zeta_compras.confirm_once(page,state,'cabecera',state_path=Path('synthetic.json'))
        self.assertEqual(ledger.call_args.args[1]['clave'],state['clave'])
        page.locator.return_value.evaluate.assert_called_once()

    def test_partial_header_with_existing_lines_is_never_repeated(self):
        page=MagicMock()
        invoice={'clave':'P|111|A|1','cfe':{'numero':'1','serie':'A','moneda':'UYU'},'proveedor':{'codigoZeta':'P'}}
        previous={'docid':'42','sha256XML':'hash','lineas_confirmadas':[]}
        values={'#vEMPRUT':'R','#vDOCNUMERO':'1','#vDOCSERIE':'A','#vPRVIDDOC':'P','#vCMPIDDOC':'26','#vMNDIDDOC':'1','#GridContainerDataV':'[[1]]'}
        page.locator.side_effect=lambda selector:MagicMock(input_value=MagicMock(return_value=values.get(selector,'')))
        with patch.object(cargar_lote,'plan_for',return_value=(invoice,{}, {'code':'26'})),patch.object(cargar_lote,'company_id',return_value='C'),patch.object(cargar_lote,'click_readonly'),patch.object(cargar_lote,'wait_path'),patch.object(cargar_lote,'finish_lines') as finish:
            with self.assertRaisesRegex(ValueError,'ya tiene lineas'):
                cargar_lote.resume_empty_header(page,invoice,{'sha256XML':'hash'},previous,[{'docid':'42','edit':'edit'}],{'rut':'R','id':'C'})
            finish.assert_not_called()

    def test_partial_header_reuses_only_empty_record_in_the_same_sector(self):
        page=MagicMock()
        invoice={'clave':'P|111|A|1','cfe':{'numero':'1','serie':'A','moneda':'UYU'},
                 'proveedor':{'codigoZeta':'P'},'zeta':{'centroCosto':'AB'}}
        previous={'docid':'42','sha256CFE':'same-cfe','sha256XML':'old-envelope'}
        source={'sha256CFE':'same-cfe','sha256XML':'new-envelope'}
        rows=[{'docid':'42','edit':'edit'}]
        fields={'#vEMPRUT':'R','#vDOCNUMERO':'1','#vDOCSERIE':'A','#vPRVIDDOC':'P',
                '#vCMPIDDOC':'21','#vMNDIDDOC':'1','#GridContainerDataV':'[]','#DOCID':'42'}
        center=MagicMock()
        center.count.return_value=1
        center.input_value.return_value='HK'
        page.locator.side_effect=lambda selector: (center if 'CENIDDOC' in selector else
                                                    MagicMock(input_value=MagicMock(return_value=fields.get(selector,''))))
        profile={'code':'21','editor':'lineacompras'}
        with patch.object(cargar_lote,'plan_for',return_value=(invoice,{},profile)), \
             patch.object(cargar_lote,'company_id',return_value='C'), \
             patch.object(cargar_lote,'read_totals',return_value={'neto':'0','iva':'0','total':'0'}), \
             patch.object(cargar_lote,'click_readonly'),patch.object(cargar_lote,'wait_path'), \
             patch.object(cargar_lote,'save_operation_state'),patch.object(cargar_lote,'finish_lines') as finish:
            with self.assertRaisesRegex(ValueError,'varios comprobantes'):
                cargar_lote.resume_empty_header(page,invoice,source,previous,rows+[{'docid':'43'}],{'rut':'R','id':'C'})
            with self.assertRaisesRegex(ValueError,'sector de la cabecera'):
                cargar_lote.resume_empty_header(page,invoice,source,previous,rows,{'rut':'R','id':'C'})
            finish.assert_not_called()
            center.input_value.return_value='AB'
            state=cargar_lote.resume_empty_header(page,invoice,source,previous,rows,{'rut':'R','id':'C'})
            self.assertEqual(state['docid'],'42')
            self.assertEqual(state['lineas_confirmadas'],[])
            finish.assert_called_once()

    def test_current_journal_resolution_takes_precedence_over_migrated_attempt(self):
        key='P|111|A|1'
        with tempfile.TemporaryDirectory() as tmp, patch.object(cargar_lote,'BASE',Path(tmp)):
            archive=Path(tmp)/'entrada/migracion_anterior'
            archived_state=archive/cargar_lote.operation_path(key)
            archived_state.parent.mkdir(parents=True)
            state={'clave':key,'estado':'INCIERTO','guardado_iniciado':True,'docid':'42'}
            archived_state.write_text(json.dumps(state),encoding='utf-8-sig')
            archived_log=archive/'estado/intentos.jsonl'
            archived_log.write_text(json.dumps(state)+'\n',encoding='utf-8')
            self.assertEqual(cargar_lote.incomplete_operation(key),state)
            self.assertIn(key,cargar_lote.unresolved_attempts(archived_log))
            current=Path(tmp)/cargar_lote.operation_path(key)
            current.parent.mkdir(parents=True)
            current.write_text(json.dumps(dict(state,estado='CONFIRMADO')),encoding='utf-8')
            current_log=Path(tmp)/'estado/intentos.jsonl'
            current_log.write_text(json.dumps(dict(state,estado='CONFIRMADO'))+'\n',encoding='utf-8')
            self.assertIsNone(cargar_lote.incomplete_operation(key))
            self.assertNotIn(key,cargar_lote.unresolved_attempts(archived_log,current_log))

    def test_generic_numberless_purchase_blocks_duplicate_by_date_and_total(self):
        invoice={'cfe':{'fecha':'2026-10-14','numero':'10507','total':'366'},'proveedor':{'codigoZeta':'G','generico':True}}
        row={'number':'','supplier':'G','text':'Bordados 366,00','docid':'42'}
        with patch.object(cargar_lote,'refresh_list',side_effect=[{'filas':[]},{'filas':[row]}]):
            absent,proof=cargar_lote.absence(MagicMock(),invoice)
        self.assertFalse(absent)
        self.assertEqual(proof[-1]['coincidencias_genericas'],[row])

    def test_cash_payment_keeps_verified_default_without_resubmitting(self):
        import zeta_compras
        page=MagicMock()
        page.locator.return_value.input_value.return_value='366,00'
        invoice={'cfe':{'moneda':'UYU'},'zeta':{'comprobante':'Compra Contado','formaPago':'1','formaPagoNombre':'Efectivo'}}
        state={'docid':'42','totales':{'total':'366'}}
        rows=[{'docid':'42','name':'Efectivo','currency':'1','amount':'366,00'}]
        with patch.object(zeta_compras,'click_readonly'),patch.object(zeta_compras,'wait_path'),patch.object(zeta_compras,'read_payment_rows',return_value=rows),patch.object(zeta_compras,'confirm_once') as confirm:
            zeta_compras.finish_cash_payment(page,invoice,state,Path('synthetic.json'))
            confirm.assert_not_called()
        self.assertEqual(state['pago_verificado']['importe'],'366')

    def test_67_does_not_match_partial_number_or_amount(self):
        invoice={'cfe':{'fecha':'2026-10-01','numero':'67'},'proveedor':{'codigoZeta':'P1'}}
        rows=[{'number':'944867','supplier':'P1'}, {'number':'71267','supplier':'P1'}, {'number':'12','supplier':'P1','text':'total 67'}, {'number':'67','supplier':'P2'}]
        with patch.object(cargar_lote,'refresh_list',return_value={'filas':rows,'consulta_completa':True}) as query:
            absent,_=cargar_lote.absence(MagicMock(),invoice)
            self.assertTrue(absent)
            self.assertFalse(query.call_args.kwargs['require_complete'])

    def test_same_supplier_number_other_series_requires_verification(self):
        invoice={'cfe':{'fecha':'2026-10-01','numero':'67','serie':'A'},'proveedor':{'codigoZeta':'P1'}}
        with patch.object(cargar_lote,'refresh_list',return_value={'filas':[{'number':'67','supplier':'P1','series':'B'}]}):
            self.assertFalse(cargar_lote.absence(MagicMock(),invoice)[0])

    def test_partial_search_checks_all_pages_before_locating_the_edit_link(self):
        invoice={'cfe':{'fecha':'2026-10-01','numero':'67','serie':'A'},'proveedor':{'codigoZeta':'P1'}}
        first={'number':'67','supplier':'P1','series':'A','docid':'41'}
        target=dict(first,docid='42')
        with patch.object(cargar_lote,'refresh_list',return_value={'filas':[first,target],'consulta_completa':True}) as query:
            self.assertFalse(cargar_lote.absence(MagicMock(),invoice,target_docid='42',scan_all=True)[0])
            self.assertIsNone(query.call_args.kwargs['stop_when'])
            self.assertFalse(cargar_lote.absence(MagicMock(),invoice,target_docid='42')[0])
            found=query.call_args.kwargs['stop_when']
            self.assertFalse(found(first))
            self.assertFalse(found(dict(target,series='B')))
            self.assertTrue(found(target))

    def test_incomplete_duplicate_query_cannot_authorize_save(self):
        invoice={'cfe':{'fecha':'2026-10-01','numero':'67'},'proveedor':{'codigoZeta':'P1'}}
        with patch.object(cargar_lote,'refresh_list',side_effect=RuntimeError('consulta paginada')):
            with self.assertRaises(RuntimeError):cargar_lote.absence(MagicMock(),invoice)

    def test_partial_search_cannot_prove_absence(self):
        invoice={'cfe':{'fecha':'2026-10-01','numero':'67'},'proveedor':{'codigoZeta':'P1'}}
        with patch.object(cargar_lote,'refresh_list',return_value={'filas':[],'consulta_completa':False}):
            with self.assertRaisesRegex(ValueError,'incompleta'):cargar_lote.absence(MagicMock(),invoice)

    def test_exempt_selector_is_checked_before_setting(self):
        page=MagicMock()
        page.locator.return_value.evaluate_all.return_value=[{'value':'0','text':'-'}]
        page.locator.return_value.input_value.return_value='0'
        with patch.object(cargar_lote,'set_control') as setter:
            cargar_lote.apply_line_tax(page,{'indicadorIVA':'1'},{'destination':'article'})
            setter.assert_called_once_with(page,'#IVAIDLIN','0')
        page.locator.return_value.evaluate_all.return_value=[{'value':'7','text':'Otro'}]
        with patch.object(cargar_lote,'set_control') as setter:
            with self.assertRaises(ValueError):cargar_lote.apply_line_tax(page,{'indicadorIVA':'1'},{'destination':'article'})
            setter.assert_not_called()

    def test_article_tax_uses_visible_rate_even_with_different_zeta_id(self):
        page=MagicMock()
        page.locator.return_value.evaluate.return_value={'value':'24','label':'24 - IVA 22,00 %'}
        with patch.object(cargar_lote,'set_control') as setter:
            cargar_lote.apply_line_tax(page,{'indicadorIVA':'3','codigoZeta':'AL103'},{'destination':'article'})
            setter.assert_not_called()

    def test_suspended_tax_requires_its_own_zeta_option(self):
        page=MagicMock()
        control=MagicMock()
        options=MagicMock()
        page.locator.side_effect=lambda selector:options if selector.endswith(' option') else control
        options.evaluate_all.return_value=[{'value':'0','text':'Exento'}]
        with self.assertRaisesRegex(ValueError,'opción inequívoca de IVA en suspenso'):
            cargar_lote.apply_line_tax(page,{'indicadorIVA':'12'},{'destination':'article'})
        control.select_option.assert_not_called()
        options.evaluate_all.return_value.append({'value':'31','text':'31 - IVA en suspenso'})
        control.input_value.side_effect=['0','31']
        control.evaluate.return_value='31 - IVA en suspenso'
        with patch.object(cargar_lote,'wait_value'):
            cargar_lote.apply_line_tax(page,{'indicadorIVA':'12'},{'destination':'article'})
        control.select_option.assert_called_once_with(value='31',timeout=5000)

    def test_grouped_total_requires_exact_match_even_if_the_model_would_accept_it(self):
        actual, expected={'total':'100.01'}, {'total':'100.00'}
        with self.assertRaisesRegex(ValueError,'al centésimo'):
            cargar_lote.rounding_differences(actual,expected,rounding_model=actual,exact=True)

    def test_manual_tax_uses_the_zeta_options_for_the_destination_type(self):
        options=[{'value':str(value),'text':label} for value,label in enumerate(
            ['-','1 - IVA 10%','2 - IVA 22%','3 - IVA 10% Gastos','4 - IVA 22% Gastos'])]
        for indicator,choice,kind,value in [('11','1','article','0'),('11','1','concept','0'),('12','1','concept','0'),('2','2','article','1'),('3','3','concept','4')]:
            with self.subTest(indicator=indicator,kind=kind):
                page=MagicMock()
                control=MagicMock()
                option_list=MagicMock()
                page.locator.side_effect=lambda selector:option_list if selector.endswith(' option') else control
                option_list.evaluate_all.return_value=options
                control.input_value.side_effect=['unused',value]
                control.evaluate.return_value=options[int(value)]['text']
                with patch.object(cargar_lote,'wait_value'):
                    cargar_lote.apply_line_tax(page,{'indicadorIVA':indicator,'ivaZeta':choice},{'destination':kind})
                control.select_option.assert_called_once_with(value=value,timeout=5000)

    def test_article_tax_disagrees_with_xml_even_if_zeta_id_used_to_match(self):
        page=MagicMock()
        page.locator.return_value.evaluate.return_value={'value':'2','label':'2 - IVA 10%'}
        with self.assertRaisesRegex(ValueError,r'Renglón XML 4, artículo AL103.*requiere 22%.*IVA 10%'):
            cargar_lote.apply_line_tax(page,{'indicadorIVA':'3','codigoZeta':'AL103','linea':'4'},{'destination':'article'})

    def test_zeta_rounding_limit_applies_to_each_document_total(self):
        with patch.object(cargar_lote,'ROUNDING_TOLERANCE',Decimal('1')):
            self.assertEqual(cargar_lote.rounding_differences({'total':'101'},{'total':'100'}),{'total':'1'})
            with self.assertRaises(ValueError):cargar_lote.rounding_differences({'total':'101.01'},{'total':'100'})

    def test_actual_pagination_controls_collect_all_pages(self):
        import zeta_compras
        position=[1]
        page=MagicMock()
        pagination=MagicMock()
        pagination.inner_text.side_effect=lambda:f'Página {position[0]} de 3'
        pagination.locator.return_value.count.return_value=1
        grid=MagicMock()
        grid.evaluate.side_effect=lambda js:[{'number':['944867','71267','67'][position[0]-1],'supplier':'P1','series':'A','docid':str(position[0])}]
        filters={'#vDOCFECHA1':'01/06/26','#vDOCFECHA1_TO':'13/10/26','#vFILTERFULLTEXT':'67'}
        def locator(selector):
            if selector=='#GRIDPAGINATIONBARContainer_DVPaginationBar':return pagination
            if selector=='#GridContainerTbl':return grid
            value=MagicMock();value.input_value.return_value=filters[selector];return value
        page.locator.side_effect=locator
        page.expect_response.side_effect=lambda *args,**kwargs:nullcontext(MagicMock())
        with patch.object(zeta_compras,'set_control'),patch.object(zeta_compras,'click_readonly',side_effect=lambda target:position.__setitem__(0,position[0]+1)),patch.object(zeta_compras,'wait_value',side_effect=lambda read,valid,message:self.assertTrue(valid(read()))):
            result=zeta_compras.refresh_list(page,'01/06/26','13/10/26','67')
            position[0]=1
            early=zeta_compras.refresh_list(page,'01/06/26','13/10/26','67',stop_when=lambda row:row['number']=='944867')
            position[0]=1
            pagination.inner_text.side_effect=lambda:f'Página {position[0]} de 70'
            filters['#vFILTERFULLTEXT']='13'
            bounded=zeta_compras.refresh_list(page,'01/06/26','13/10/26','13',require_complete=False)
        self.assertEqual([r['number'] for r in result['filas']],['944867','71267','67'])
        self.assertEqual(result['paginas'],3)
        self.assertTrue(result['consulta_completa'])
        self.assertFalse(early['consulta_completa'])
        self.assertEqual(len(early['filas']),1)
        self.assertEqual(position[0],1)
        self.assertEqual(bounded['paginas'],70)
        self.assertFalse(bounded['consulta_completa'])
        self.assertEqual(len(bounded['filas']),1)


if __name__=='__main__':unittest.main()
