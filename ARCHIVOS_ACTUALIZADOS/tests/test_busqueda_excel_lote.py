"""La revisión normal usa un Excel del lote sin consultas por factura."""
from contextlib import ExitStack
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/backend'))
import cargar_lote
import zeta_export


def invoice(number='13'):
    return {'clave':'R|111|A|'+number,'proveedor':{'nombre':'Proveedor','rut':'000000000001','codigoZeta':'P1'},
            'cfe':{'numero':number,'serie':'A','tipo':'111','fecha':'2026-11-20','total':'100','moneda':'UYU'},
            'zeta':{'comprobante':'Compra Crédito'}}


def row(number='13'):
    return {'numero':number,'serie':'A','codigo':'P1','rut':'000000000001','nombre':'PROVEEDOR',
            'tipo':'COMPRA CREDITO','clase':'COMPRA CREDITO','moneda':'UYU','total':'100','fecha':'2026-11-20','origen':'Sheet0:4'}


class BatchSearchTests(unittest.TestCase):
    def test_exact_number_and_generic_zero_only(self):
        target=row(); snapshot={'filas_por_numero':{'13':[target],'113':[row('113')],'13000':[row('13000')]}}
        self.assertEqual(len(cargar_lote.batch_index_matches(invoice(),snapshot)),1)
        self.assertEqual(cargar_lote.batch_index_matches(invoice('12'),snapshot),[])
        self.assertEqual(cargar_lote.batch_index_matches(invoice(),{'filas_por_numero':{'0':[row('0')]}})[0][1],'revisar')

    def test_one_download_covers_the_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'Compras.xlsx';path.write_bytes(b'fixture')
            with patch.object(cargar_lote,'BASE',Path(directory)),patch.object(cargar_lote,'invoice_search_period',return_value=('01/06/26','23/11/26')),patch.object(zeta_export,'apply_export_filters') as filters,patch.object(zeta_export,'download_excel',return_value=path) as download,patch.object(zeta_export,'validate_export',return_value=1),patch.object(cargar_lote,'read_excel',return_value=([row()],[])):
                snapshot=cargar_lote.download_batch_index(MagicMock(),[invoice(),invoice('14')])
                download.assert_called_once();filters.assert_called_once()
                self.assertEqual(list(snapshot['filas_por_numero']),['13'])

    def test_precheck_uses_one_snapshot_and_never_searches_each_invoice(self):
        with tempfile.TemporaryDirectory() as directory,ExitStack() as stack:
            base=Path(directory);(base/'entrada/xml').mkdir(parents=True)
            (base/'configuracion_zeta.json').write_text('{"empresa_rut":"000000000003"}')
            page=MagicMock();report=base/'salida/carga.json'
            stack.enter_context(patch.object(cargar_lote,'BASE',base))
            stack.enter_context(patch.object(cargar_lote,'REPORT',report))
            stack.enter_context(patch.object(cargar_lote,'connect_chrome'))
            stack.enter_context(patch.object(cargar_lote,'choose_page',return_value=page))
            stack.enter_context(patch.object(cargar_lote,'sync_playwright'))
            stack.enter_context(patch('zeta_session.prepare_session',return_value={'rut':'000000000003','seleccionada':True}))
            stack.enter_context(patch.object(cargar_lote,'company_id',return_value='1'))
            stack.enter_context(patch.object(cargar_lote,'wait_path'))
            stack.enter_context(patch.object(cargar_lote,'verify_company',return_value={'id':'1','rut':'000000000003'}))
            stack.enter_context(patch.object(cargar_lote,'control_value',side_effect=lambda key:{'numero':'999','nombre':'Control'}[key]))
            query=stack.enter_context(patch.object(cargar_lote,'refresh_list',return_value={'filas':[{'number':'999','text':'Control'}]}))
            absent=stack.enter_context(patch.object(cargar_lote,'absence',side_effect=AssertionError('No paginar por factura')))
            snap=stack.enter_context(patch.object(cargar_lote,'download_batch_index',return_value={'filas_por_numero':{},'archivo':'fixture.xlsx','sha256':'abc','desde':'01/06/26','hasta':'23/11/26'}))
            old=invoice('15');old['cfe']['fecha']='2026-05-31'
            self.assertEqual(cargar_lote.run(payload={'comprobantes':[invoice(),invoice('14'),old]},duplicates_only=True),0)
            snap.assert_called_once();absent.assert_not_called();query.assert_not_called()
            results=json.loads(report.read_text())['comprobantes']
            self.assertEqual([r['estado'] for r in results],['AUSENTE_VERIFICADO','AUSENTE_VERIFICADO','FUERA_PERIODO_BUSQUEDA'])


if __name__=='__main__':unittest.main()
