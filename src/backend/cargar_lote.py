"""Recorre todos los CFE; carga únicamente ausencias verificadas y formularios validados."""

from runtime_paths import DATA_DIR, CODE_DIR, APP_DIR, APP_URL, company_rut, control_value, category_provider_rut
import argparse
import csv
from collections import Counter
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import re
from pathlib import Path

from playwright.sync_api import sync_playwright
from conciliar import BASE,one_file,already_registered,invoice_issues,read_excel,match_zeta
from revisar_lote import source_index
from xml_source import preview_net_lines,ignored_line_indices,non_monetary_line_indices,rounding_line_indices,validate_zeta_vat_choice,apply_tax_treatments
from chrome_connection import connect_chrome,choose_page
from zeta_compras import LIST,refresh_list,prepare_header,select_supplier_exact,set_control,localized,money,unit_price,input_price,tax_rate,adapt_zeta_rounding,read_totals,confirm_once,SupplierApprovalRequired,validate_supplier_catalog,finish_cash_payment,verify_purchase_cashbox
from zeta_ui_runtime import wait_path,wait_value,select_article,prompt_frame,open_prompt,click_readonly,select_prompt_result
from informe_pendientes import write_report
from search_scope import invoice_search_period, search_period, search_window
from zeta_bot import exclusive_lock,save_state,append_ledger,unresolved_attempts,stamp

REPORT=BASE/'salida/lote/carga.json'
PROFILES={'Compra Crédito':{'code':'21','destination':'article','editor':'lineacompras'},
          'Compra Crédito Gastos':{'code':'26','destination':'concept','editor':'lineagastos'},
          'Compra Contado':{'code':'23','destination':'article','editor':'lineacompras'},
          'Compra Contado Gastos':{'code':'28','destination':'concept','editor':'lineagastos'},
          # Zeta's conventional codes; the live form checks the type and label before any write.
          'Nota de Crédito Compra':{'code':'22','destination':'article','editor':'lineacompras','credit_note':True},
          'Nota de Crédito Compra Gastos':{'code':'27','destination':'concept','editor':'lineagastos','credit_note':True}}
ROUNDING_TOLERANCE=Decimal('1.00')


def rounding_differences(actual,expected,*,rounding_model=None,exact=False):
    differences={key:Decimal(str(actual[key]))-Decimal(str(value)) for key,value in expected.items()}
    if exact:
        if any(differences.values()):
            raise ValueError('Los importes agrupados deben coincidir al centésimo. Zeta: '+str(actual)+'. XML: '+str(expected))
        return {}
    if rounding_model is not None and all(Decimal(str(actual[k])).is_finite() and abs(Decimal(str(actual[k]))-Decimal(str(rounding_model[k])))<=Decimal('.01') for k in expected):
        return {key:str(value) for key,value in differences.items() if value}
    if any(not value.is_finite() or abs(value)>ROUNDING_TOLERANCE for value in differences.values()):
        raise ValueError('Diferencia no explicada por redondeo; tolerancia '+str(ROUNDING_TOLERANCE)+'. Zeta: '+str(actual)+'; esperado: '+str(expected)+'; diferencias: '+str(differences))
    return {key:str(value) for key,value in differences.items() if value}


def allow_rounding(plan):
    plan=deepcopy(plan)
    exact=plan.get('agrupadoPorIVA') is True
    tolerance=Decimal(0) if exact else ROUNDING_TOLERANCE
    actual={key:Decimal(0) for key in ('neto','iva','total')}
    expected={key:Decimal(0) for key in actual}
    for line in plan['lineas']:
        price=unit_price(line);quantity=Decimal(line['cantidadXML'])
        base=(price*quantity).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
        rate=tax_rate(line)
        tax=(base*rate).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
        for key,value,field in [('neto',base,'baseEsperada'),('iva',tax,'ivaEsperado'),('total',base+tax,'totalEsperado')]:
            actual[key]+=value;expected[key]+=Decimal(line[field])
        line['toleranciaRedondeo']=str(tolerance)
    plan['toleranciaRedondeo']=str(tolerance)
    plan['diferenciasRedondeoPrevistas']=rounding_differences(actual,plan.get('totalesZeta',plan.get('totalesXML',expected)),rounding_model=actual,exact=exact)
    return plan


def checksum(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def save_operation_state(path,state):
    # Journal de operaciones; no conservar el XML ni el JSON de conversión.
    save_state(path,{key:value for key,value in state.items() if key!='plan'})


def public_result(item):
    if item['estado']=='AUSENTE_VERIFICADO':return 'NO EXISTE EN ZETA; CONTINUAR REVISIÓN'
    if item['estado']=='CONFIRMADO':return 'CARGADA'
    if item['estado'] in {'YA_CONFIRMADO_LOCAL','RESULTADOS_EN_ZETA_NO_CARGAR'}:return 'YA CARGADA'
    if item['estado']=='APTO_PENDIENTE_GUARDADO':return 'NO CARGADA (PRUEBA SIN GUARDAR)'
    return 'NO CARGADA'


def operation_path(key):
    return Path('estado/facturas')/(hashlib.sha256(key.encode()).hexdigest()+'.json')


def incomplete_operation(key):
    path=BASE/operation_path(key)
    if not path.exists():
        path=BASE/'entrada/migracion_anterior'/operation_path(key)
    if not path.exists():return None
    state=json.loads(path.read_text(encoding='utf-8-sig'))
    if state.get('estado')!='CONFIRMADO' and state.get('guardado_iniciado'):
        return state
    return None


def same_attempt_source(previous, source):
    if not source or previous.get('clave') not in {None, source.get('clave')}:
        return False
    field = 'sha256CFE' if previous.get('sha256CFE') else 'sha256XML'
    return bool(previous.get(field) and previous[field] == source.get(field))


def reconcile_absent_attempt(page, invoice, source, previous, expected_company):
    """Liberar un intento solo después de dos consultas vacías en la misma empresa."""
    key=invoice['clave']
    if not source or source.get('receptor')!=expected_company['rut']:
        raise ValueError('No se puede verificar el receptor del intento interrumpido.')
    if previous and not same_attempt_source(previous,source):
        raise ValueError('El XML no coincide con el intento interrumpido.')
    company=recover_list(page,expected_company)
    absent,proof=absence(page,invoice)
    if not absent or not proof or any(q.get('filas')!=[] for q in proof):
        raise ValueError('No se confirmó la ausencia del intento; revisar su estado en Zeta.')
    path=BASE/operation_path(key)
    event={'clave':key,'estado':'AUSENCIA_VERIFICADA','fecha':stamp(),
           'empresa':company,'consultas_actuales':proof,'docid_anterior':(previous or {}).get('docid','')}
    if previous:
        save_operation_state(BASE/'estado/reconciliaciones'/(hashlib.sha256(key.encode()).hexdigest()+'_'+stamp().replace(':','-')+'.json'),previous)
        save_operation_state(path,{**previous,'estado':'AUSENCIA_VERIFICADA',
            'guardado_iniciado':False,'guardado_real':False,'docid':'','lineas_confirmadas':[],
            'reconciliacion':event})
    append_ledger(BASE/'estado/intentos.jsonl',event)
    return event


def recover_list(page,expected_company,*,allow_company_id=False):
    # Solo navegación/consulta. Nunca reintentar la factura que falló.
    page.goto(LIST,wait_until='load');wait_path(page,'/z.gestion.comprobantes.compras')
    if allow_company_id:
        try:
            active_id=company_id(page)
        except Exception:
            # Algunos listados no exponen el ID: volver al control completo.
            pass
        else:
            if active_id!=expected_company['id']:
                raise ValueError('La empresa activa cambió durante el lote.')
            return {**expected_company,'recuperada_por':'id_empresa','fecha_recuperacion':stamp()}
    control=refresh_list(page,*search_period(),control_value('numero'),require_complete=False)
    proof=verify_company(page,control)
    if proof['id']!=expected_company['id'] or proof['rut']!=expected_company['rut']:
        raise ValueError('No se pudo restablecer la empresa del lote.')
    return proof


def confirm_supplier_locally(supplier,actual,fingerprints,*,ask=input):
    """Confirmación de identidad local, antes de guardar, sin modificar Zeta."""
    # Un código o RUT contradictorio nunca llega a esta consulta.
    try:validate_supplier_catalog(supplier,actual,{})
    except SupplierApprovalRequired:pass
    else:raise ValueError('Esta confirmación solo corresponde a proveedores sin RUT.')
    print('\nPROVEEDOR SIN RUT EN ZETA',flush=True)
    print(f"XML: {supplier.get('nombre','')} — RUT {supplier['rut']}",flush=True)
    print(f"Zeta: {actual['codigoZeta']} — {actual['nombre']} — RUT vacío",flush=True)
    answer='CONFIRMAR '+actual['codigoZeta']
    try:response=ask(f'Si son el mismo proveedor, escribí {answer}. Enter lo deja pendiente: ')
    except (EOFError,OSError):response=''
    if response.strip()!=answer:raise SupplierApprovalRequired(supplier,actual)
    path=BASE/'configuracion_zeta.json'
    # No aceptar una edición simultánea de las entradas durante la consulta.
    if any(checksum(Path(file))!=digest for file,digest in fingerprints.items()):
        raise ValueError('Una entrada cambió durante la confirmación del proveedor.')
    config=json.loads(path.read_text(encoding='utf-8'))
    approvals=config.setdefault('correlaciones_proveedor_confirmadas',{})
    approvals[supplier['rut']]={'codigoZeta':actual['codigoZeta'],'nombreZeta':actual['nombre'],
        'confirmado_por_usuario':True,'fecha':stamp(),'fuente':'Confirmación escrita en la consola del bot'}
    validate_supplier_catalog(supplier,actual,approvals)
    save_state(path,config)
    fingerprints[str(path)]=checksum(path)
    return approvals


def company_id(page):
    values=page.evaluate("""() => {
        const ids=[];
        for (const [key,value] of Object.entries(gx.O)) {
            if (/EmpId$/.test(key) && typeof value==='string' && value) ids.push(value);
            if (value && typeof value==='object' && value.EmpId) ids.push(String(value.EmpId));
        }
        for (const id of ['vEMPID','EMPID']) { const e=document.getElementById(id);if(e?.value)ids.push(e.value); }
        return [...new Set(ids)];
    }""")
    if len(values)!=1:raise ValueError('Empresa activa ausente o ambigua.')
    return values[0]


def verify_company(page,control):
    rows=[r for r in control['filas'] if r['number']==control_value('numero') and r['supplier']==control_value('proveedor') and r['series']==control_value('serie')]
    if len(rows)!=1:raise ValueError('Control de empresa ambiguo.')
    click_readonly(page.locator('#'+rows[0]['edit']+' > a'));wait_path(page,'/z.gestion.comprobantes.facturacompra')
    rut=page.locator('#vEMPRUT').input_value()
    if rut!=company_rut():raise ValueError('La empresa activa no es la receptora del lote.')
    proof={'rut':rut,'id':company_id(page),'documento_control':rows[0]['docid'],'fecha':stamp()}
    page.goto(LIST,wait_until='load');wait_path(page,'/z.gestion.comprobantes.compras')
    return proof


def plan_for(invoice,source):
    source=apply_tax_treatments(source,invoice.get('tratamientosIVA',{}))
    # El centro vacío es una elección válida; nunca se reemplaza por un área.
    invoice=deepcopy(invoice)
    invoice.setdefault('zeta',{})['centroCosto']=invoice.get('zeta',{}).get('centroCosto') or ''
    ignored=set(ignored_line_indices(source,invoice))|set(non_monetary_line_indices(source))|set(rounding_line_indices(source,ROUNDING_TOLERANCE))
    supported={'1','2','3','11','12'} if invoice.get('agruparPorIVA') is True else {'1','2','3'}
    unsupported=[line for index,line in enumerate(source.get('lineas',[])) if index not in ignored and str(line.get('indicadorIVA','')) not in supported]
    if unsupported:
        line=unsupported[0]
        raise ValueError('La línea XML «'+line.get('descripcion','')+'» tiene indicador '+str(line.get('indicadorIVA',''))+
            ' sin plan validado. Requiere corregir el bot; no se resuelve cambiando el formulario, el artículo ni el IVA del XML.')
    if str(invoice.get('cfe',{}).get('tipo')) == '112' and invoice['zeta']['comprobante'].startswith('Devolución Compra'):
        raise ValueError('Devolución contado: falta verificar el circuito de reintegro a caja en Zeta. No se guarda para evitar pagos con signo incorrecto.')
    issues=invoice_issues(invoice)
    if issues:raise ValueError('; '.join(issues))
    profile=PROFILES.get(invoice['zeta']['comprobante'])
    if not profile:
        exempt=any(l.get('indicadorIVA')=='1' for l in invoice['lineas'])
        raise ValueError(('IVA exento (0%) reconocido en el XML. ' if exempt else '')+
                         'Formulario todavía no validado: '+invoice['zeta']['comprobante']+'. No requiere cambiar el IVA del XML.')
    currency=invoice['cfe']['moneda']
    if currency not in {'UYU','USD'}:raise ValueError('Moneda sin flujo validado.')
    if currency=='USD':
        rate=Decimal(source.get('tipoCambio') or '0')
        if not rate.is_finite() or rate<=0:raise ValueError('El XML en USD no incluye una cotizacion positiva.')
        invoice['cfe']['tipoCambio']=str(rate)
    if bool(profile.get('credit_note')) != (str(invoice['cfe']['tipo']) == '112'):
        raise ValueError('Tipo fiscal XML y tipo de operación Zeta incompatibles.')
    if any(l['tipoDestino']!=profile['destination'] for l in invoice['lineas']):
        raise ValueError('Destino contable distinto del formulario específico.')
    plan=preview_net_lines(source,invoice,company_rut(),rounding_tolerance=ROUNDING_TOLERANCE)
    if profile['destination']=='article' and not plan['agrupadoPorIVA']:
        try:exact_plan=adapt_zeta_rounding(plan)
        except RuntimeError:exact_plan=plan
        plan=allow_rounding(exact_plan)
    else:plan=allow_rounding(plan)
    for line in plan['lineas']:unit_price(line)
    return invoice,plan,profile


def download_batch_index(page, invoices, cancelled=None, progress=None):
    """Un único Excel actualizado para buscar el lote en memoria, sin paginar."""
    from zeta_export import apply_export_filters, download_excel, validate_export
    parse=lambda value:datetime.strptime(value,'%d/%m/%y').date()
    start,end=search_period()
    directory=BASE/'salida/indices_zeta'/datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    print('Descargando Excel de Zeta una vez para revisar todo el lote, sin recorrer páginas…',flush=True)
    if progress:progress('Aplicando el período de búsqueda en Zeta…')
    apply_export_filters(page,start,end)
    path=download_excel(page,directory,cancelled or (lambda:False),progress=progress)
    if progress:progress('Leyendo el Excel descargado y preparando la comparación…')
    count=validate_export(path)
    rows,info=read_excel(path) if count else ([],[])
    if len(rows)!=count:raise ValueError('El Excel no se pudo leer completo.')
    if any(date.fromisoformat(s['fecha_desde_filtro'])!=parse(start)
           for s in info if s.get('fecha_desde_filtro')):
        raise ValueError('El Excel descargado no refleja la fecha desde solicitada ('+start+'). Revisá las fechas de Zeta antes de reintentar.')
    index={}
    for row in rows:index.setdefault(row['numero'],[]).append(row)
    return {'filas_por_numero':index,'desde':start,'hasta':end,
            'archivo':str(path),'sha256':checksum(path),'fecha':stamp()}


def batch_index_matches(invoice, snapshot):
    rows=snapshot['filas_por_numero']
    candidates=rows.get(str(invoice['cfe']['numero']),[])+rows.get('0',[])
    matches=[]
    for row in candidates:
        status,reason=match_zeta(invoice,row)
        if status in {'seguro','revisar'}:matches.append((row,status,reason))
    return matches


def absence(page,invoice,*,target_docid='',scan_all=False):
    start,end=invoice_search_period(invoice['cfe']['fecha'],today=date.today())
    number=str(invoice['cfe']['numero'])
    def same_number(row):
        return row.get('number')==number and row.get('supplier')==invoice['proveedor']['codigoZeta']
    def found(row):
        return same_number(row) and (not target_docid or
            (row.get('docid')==target_docid and row.get('series')==invoice['cfe']['serie']))
    query=refresh_list(page,start,end,number,require_complete=False,stop_when=None if scan_all else found)
    if scan_all and not query.get('consulta_completa'):
        raise ValueError('Búsqueda incompleta de la cabecera parcial.')
    if any(same_number(row) for row in query['filas']):return False,[query]
    if invoice['proveedor'].get('generico'):
        day=date.fromisoformat(invoice['cfe']['fecha']).strftime('%d/%m/%y')
        generic=refresh_list(page,day,day,'',require_complete=False)
        total=format(Decimal(str(invoice['cfe']['total'])),',.2f').translate(str.maketrans({',':'.','.':','}))
        matches=[r for r in generic['filas'] if r.get('supplier')==invoice['proveedor']['codigoZeta'] and r.get('number','') in {'','0',None} and re.search(r'(?<![\d.,])'+re.escape(total)+r'(?![\d.,])',r.get('text',''))]
        if matches:return False,[query,dict(generic,coincidencias_genericas=matches)]
        if not generic.get('consulta_completa'):
            raise ValueError('Búsqueda incompleta del proveedor genérico; revisar su Excel.')
    if not query.get('consulta_completa'):raise ValueError('Busqueda incompleta; no se demuestra ausencia.')
    return True,[query]


def select_expense_concept(page,line):
    # Enlace y catálogo reales; no asignar IDs de conceptos directamente.
    selector='a[href*="z.gestion.configuracion.conceptosgastosprompt"]'
    link=page.locator(selector)
    if link.count()!=1:raise ValueError('Buscador de conceptos ausente o ambiguo.')
    href=link.get_attribute('href') or ''
    if not href.startswith("javascript:gx.popup.openPrompt('z.gestion.configuracion.conceptosgastosprompt'"):
        raise ValueError('Enlace de conceptos diferente al capturado.')
    link.evaluate("element => { const href=element.getAttribute('href'); new Function(href.slice(11)).call(element); }")
    frame=prompt_frame(page)
    set_control(frame,'#vFILTERFULLTEXT',line['descripcionZeta'])
    frame.evaluate("gx.O.executeServerEvent('REFRESH',true,null,false,false)")
    row=frame.locator('#GridContainerTbl tbody tr').filter(has=frame.get_by_text(line['codigoZeta'],exact=True)).filter(has=frame.get_by_text(line['descripcionZeta'],exact=True))
    wait_value(lambda:row.count(),lambda count:count==1,'Concepto ausente o ambiguo en el catálogo.')
    expected=line['codigoZeta']+' - '+line['descripcionZeta']
    select_prompt_result(row.locator('[id^=span_vSELECT] > a'),
        lambda:page.locator('#CONCEPTOIDLIN').input_value(),lambda text:text==expected,'Concepto seleccionado distinto de Cerecito.')
    page.locator('#CONCEPTOIDLIN').press('Tab')
    page.evaluate('async()=>{await gx.O.Valid_Conceptoidlin()}')
    wait_value(lambda:page.evaluate('gx.isInputEnabled() && !gx.evt.processing && !gx.spa.isNavigating()'),bool,'El concepto sigue validando sus valores por defecto.')


def save_invoice(page,invoice,plan,profile,state,state_path):
    # Ningún reintento: una pérdida de respuesta bloquea solo esta factura.
    verify_purchase_cashbox(page,invoice)
    state['guardado_iniciado']=True
    if 'caja' in invoice['zeta']:
        state['caja'] = invoice['zeta']['caja']
    confirm_once(page,state,'cabecera',state_path=state_path)
    wait_path(page,'/z.gestion.comprobantes.'+profile['editor'])
    docid=page.locator('#DOCID').input_value()
    if not docid.isdigit() or int(docid)==0:raise ValueError('Cabecera sin ID persistido.')
    state.update(docid=docid,guardado_real=True,estado='CABECERA_CONFIRMADA');save_operation_state(state_path,state)
    finish_lines(page,invoice,plan,profile,state,state_path)


def resume_empty_header(page,invoice,source,previous,rows,expected_company):
    """Complete a journaled header only when identity and an empty grid agree."""
    if not previous or not previous.get('docid') or previous.get('lineas_confirmadas'):
        raise ValueError('El registro parcial requiere revision de sus lineas.')
    if not same_attempt_source(previous,source):
        raise ValueError('El XML del registro parcial no coincide.')
    invoice,plan,profile=plan_for(invoice,source)
    matches=[r for r in rows if r.get('docid')==previous['docid']]
    if len(rows)>1:
        raise ValueError('Hay varios comprobantes con la misma serie y número. Revisá cuál corresponde antes de completar la carga.')
    if len(matches)!=1 or not matches[0].get('edit'):
        raise ValueError('No se encontró una cabecera editable para el ID del intento. Buscá ese ID en Zeta.')
    click_readonly(page.locator('#'+matches[0]['edit']+' > a'))
    wait_path(page,'/z.gestion.comprobantes.facturacompra')
    fields={'#vEMPRUT':expected_company['rut'],'#vDOCNUMERO':str(invoice['cfe']['numero']),
            '#vDOCSERIE':invoice['cfe']['serie'],'#vPRVIDDOC':invoice['proveedor']['codigoZeta'],
            '#vCMPIDDOC':profile['code'],'#vMNDIDDOC':{'UYU':'1','USD':'2'}[invoice['cfe']['moneda']]}
    if company_id(page)!=expected_company['id'] or any(page.locator(k).input_value()!=v for k,v in fields.items()):
        raise ValueError('La identidad de la cabecera parcial no coincide.')
    if invoice['cfe']['moneda']=='USD' and money(page.locator('#vDOCTC').input_value())!=Decimal(invoice['cfe']['tipoCambio']):
        raise ValueError('La cotizacion de la cabecera parcial no coincide con el XML.')
    if json.loads(page.locator('#GridContainerDataV').input_value())!=[] or any(Decimal(v)!=0 for v in read_totals(page).values()):
        raise ValueError('La cabecera parcial ya tiene lineas o importes. Compará su detalle con el XML antes de completar en Zeta.')
    expected_center = invoice.get('zeta',{}).get('centroCosto','')
    center = page.locator('input#vCENIDDOC, select#vCENIDDOC, input#CENIDDOC, select#CENIDDOC')
    if center.count()!=1 or center.input_value()!=expected_center:
        raise ValueError('El sector de la cabecera parcial requiere verificación. Abrí el ID en Zeta y comparalo con el sector elegido en Cerecito.')
    path=BASE/operation_path(invoice['clave'])
    state=dict(previous,clave=invoice['clave'],estado='CABECERA_CONFIRMADA',guardado_iniciado=True,
               guardado_real=True,lineas_confirmadas=[],plan=plan)
    if source.get('sha256CFE'):state['sha256CFE']=source['sha256CFE']
    click_readonly(page.locator('#BTNENTER'))
    wait_path(page,'/z.gestion.comprobantes.'+profile['editor'])
    if page.locator('#DOCID').input_value()!=state['docid']:raise ValueError('El editor no corresponde a la cabecera parcial.')
    if profile['code'] in {'23', '28'}:
        box_field = '#vCAJAIDDOC' if page.locator('select#vCAJAIDDOC').count() else '#CAJAIDDOC'
        verify_purchase_cashbox(page,invoice,box_field)
    save_operation_state(path,state)
    finish_lines(page,invoice,plan,profile,state,path)
    return state


def apply_line_tax(page,line,profile):
    indicator=line['indicadorIVA']
    if 'ivaZeta' in line:
        apply_manual_tax(page,indicator,line['ivaZeta'],profile)
    elif indicator=='12':
        select_suspended_tax(page)
    elif indicator=='1':
        options=page.locator('#IVAIDLIN option').evaluate_all("options=>options.map(o=>({value:o.value,text:o.textContent.trim()}))")
        if not any(o['value']=='0' and o['text'] in {'-','0 -','0 - Exento','Exento'} for o in options):
            raise ValueError('La opción de IVA sin impuesto cambió en Zeta; no se confirma la línea exenta.')
        set_control(page,'#IVAIDLIN','0')
        if page.locator('#IVAIDLIN').input_value()!='0':raise ValueError('Zeta no seleccionó IVA cero para la línea exenta.')
    elif profile['destination']=='concept':
        value,label={'2':('3','3 - IVA 10% Gastos'),'3':('4','4 - IVA 22% Gastos')}[indicator]
        options=page.locator('#IVAIDLIN option').evaluate_all("options=>options.map(o=>({value:o.value,text:o.textContent.trim()}))")
        if not any(o=={'value':value,'text':label} for o in options):raise ValueError('IVA de gastos diferente del catálogo verificado.')
        page.locator('#IVAIDLIN').select_option(value=value)
        page.locator('#IVAIDLIN').press('Tab')
        wait_value(lambda:page.evaluate('gx.isInputEnabled() && !gx.evt.processing && !gx.spa.isNavigating()'),bool,'El IVA sigue validando.')
        if page.locator('#IVAIDLIN').input_value()!=value:raise ValueError('Zeta no conserva el IVA del XML.')
    else:
        validate_article_tax(page,line)


def apply_manual_tax(page,indicator,choice,profile):
    validate_zeta_vat_choice(indicator,choice)
    if choice=='1':
        value='0'
        labels={'-','0 -','0 - Exento','Exento','Sin IVA'}
    elif profile['destination']=='concept':
        value,label={'2':('3','3 - IVA 10% Gastos'),'3':('4','4 - IVA 22% Gastos')}[choice]
        labels={label}
    else:
        value,label={'2':('1','1 - IVA 10%'),'3':('2','2 - IVA 22%')}[choice]
        labels={label}
    options=page.locator('#IVAIDLIN option').evaluate_all("options=>options.map(o=>({value:o.value,text:o.textContent.trim()}))")
    matches=[option for option in options if option['value']==value]
    if len(matches)!=1 or matches[0]['text'] not in labels:
        raise ValueError('Zeta no muestra la opción de IVA seleccionada para este destino.')
    control=page.locator('#IVAIDLIN')
    if control.input_value()!=value:
        if not control.is_enabled():raise ValueError('Zeta bloqueó el selector de IVA para este destino.')
        control.select_option(value=value,timeout=5000)
        control.press('Tab')
        wait_value(lambda:page.evaluate('gx.isInputEnabled() && !gx.evt.processing && !gx.spa.isNavigating()'),bool,'El IVA sigue validando.')
    if control.input_value()!=value or control.evaluate('select=>select.selectedOptions[0]?.textContent.trim()')!=matches[0]['text']:
        raise ValueError('Zeta no conservó la opción de IVA seleccionada.')


def select_suspended_tax(page):
    control=page.locator('#IVAIDLIN')
    options=page.locator('#IVAIDLIN option').evaluate_all("options=>options.map(o=>({value:o.value,text:o.textContent.trim()}))")
    matches=[option for option in options if option['value'] and re.search(
        r'\biva\s+(?:en\s+)?suspenso\b',option['text'],re.I) and not re.search(r'[1-9][0-9.,]*\s*%',option['text'])]
    if len(matches)!=1 or sum(option['value']==matches[0]['value'] for option in options)!=1:
        raise ValueError('Zeta debe mostrar una opción inequívoca de IVA en suspenso para el destino seleccionado.')
    value=matches[0]['value']
    if control.input_value()!=value:
        if not control.is_enabled():
            raise ValueError('El destino elegido debe aplicar IVA en suspenso en la ficha de Zeta.')
        control.select_option(value=value,timeout=5000)
        control.press('Tab')
        wait_value(lambda:page.evaluate('gx.isInputEnabled() && !gx.evt.processing && !gx.spa.isNavigating()'),bool,'El IVA sigue validando.')
    selected=control.evaluate('select=>select.selectedOptions[0]?.textContent.trim()')
    if control.input_value()!=value or selected!=matches[0]['text']:
        raise ValueError('Zeta no conservó el IVA en suspenso.')


def validate_article_tax(page,line):
    expected={'2':10,'3':22}[line['indicadorIVA']]
    selected=page.locator('#IVAIDLIN').evaluate('''select => ({
        value: select.value, label: select.selectedOptions[0]?.textContent.trim() || ''
    })''')
    label=selected['label']
    rates={Decimal(rate.replace(',','.')) for rate in re.findall(r'(\d+(?:[.,]\d+)?)\s*%',label)}
    if not rates:
        # The purchase form uses these IDs when the label omits the percentage.
        if re.search(r'\b(?:exent[oa]s?|sin (?:iva|impuesto))\b',label,re.I):
            rates={0}
        elif re.search(r'\bm[ií]nim[oa]\b',label,re.I):
            rates={10}
        elif re.search(r'\bb[aá]sic[oa]\b',label,re.I):
            rates={22}
        elif selected['value'] in {'1','2'}:
            rates={{'1':10,'2':22}[selected['value']]}
    if rates != {expected}:
        number = line.get('linea') or str(line.get('origenes',[0])[0]+1)
        actual = label or 'sin etiqueta'
        if selected['value']:
            actual += ' (ID de IVA '+selected['value']+')'
        raise ValueError(f'Renglón XML {number}, artículo {line["codigoZeta"]}. El XML requiere {expected}% y Zeta muestra {actual}. Revisá el artículo asignado.')


def finish_lines(page,invoice,plan,profile,state,state_path):
    docid=state['docid']
    exact=plan.get('agrupadoPorIVA') is True
    rounding_model={key:Decimal(0) for key in ('neto','iva','total')}
    for index,line in enumerate(plan['lineas']):
        if index:
            click_readonly(page.locator('#BTNENTER'));wait_path(page,'/z.gestion.comprobantes.'+profile['editor'])
        if page.locator('#DOCID').input_value()!=docid:raise ValueError('El editor pertenece a otro comprobante.')
        if profile['destination']=='article':
            select_article(page,line['codigoZeta'],line['descripcionZeta'])
            wait_value(lambda:page.evaluate('gx.isInputEnabled() && !gx.evt.processing && !gx.spa.isNavigating()'),
                       bool,'Zeta sigue validando el artículo.')
        else:select_expense_concept(page,line)
        mode=page.locator('#PRVIVAINCDOC').input_value() if profile['destination']=='article' else 'N'
        price=input_price(line,mode)
        amount=price*Decimal(line['cantidadXML'])
        rate=tax_rate(line)
        base=(amount/(1+rate) if mode=='S' else amount).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
        tax=(base*rate).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
        total=amount.quantize(Decimal('.01'),rounding=ROUND_HALF_UP) if mode=='S' else base+tax
        for key,value in [('neto',base),('iva',tax),('total',total)]:rounding_model[key]+=value
        for selector,value in [('#LINCONCEPTO',line['descripcionXML'][:50]),('#LINCANTIDAD',localized(line['cantidadXML'])),
                               ('#LINPRECIO1',localized(price)),('#LINDTO1','0'),('#LINDTO2','0'),('#LINDTO3','0')]:
            if page.locator(selector).count():set_control(page,selector,value)
            elif selector not in {'#LINDTO1','#LINDTO2','#LINDTO3'}:raise ValueError('Campo ausente en el formulario: '+selector)
        apply_line_tax(page,line,profile)
        if exact:
            if page.locator('#LINCONCEPTO').input_value()!=line['descripcionXML'][:50]:
                set_control(page,'#LINCONCEPTO',line['descripcionXML'][:50])
            if money(page.locator('#LINPRECIO1').input_value())!=price or money(page.locator('#LINCANTIDAD').input_value())!=1:
                raise ValueError('Zeta cambió el precio o la cantidad del grupo antes de guardar.')
        if profile['destination']=='article' and page.locator('#PRVIVAINCDOC').input_value()!=mode:raise ValueError('La modalidad de importes cambió antes de confirmar.')
        confirm_once(page,state,'linea_'+str(index+1),state_path=state_path)
        wait_path(page,'/z.gestion.comprobantes.facturacompra')
        page.reload(wait_until='load');wait_path(page,'/z.gestion.comprobantes.facturacompra')
        totals=read_totals(page);prefix=plan['lineas'][:index+1]
        expected={key:sum((Decimal(l[field]) for l in prefix),Decimal(0)) for key,field in [('neto','baseEsperada'),('iva','ivaEsperado'),('total','totalEsperado')]}
        if index==len(plan['lineas'])-1:expected=plan.get('totalesZeta',plan.get('totalesXML',expected))
        differences=rounding_differences(totals,expected,rounding_model=rounding_model,exact=exact)
        state['diferencias_redondeo']=differences
        state['lineas_confirmadas'].append({'indice':index,'totales':totals})
        state.update(estado='LINEA_CONFIRMADA',totales=totals);save_operation_state(state_path,state)
    finish_cash_payment(page,invoice,state,state_path)
    state.pop('motivo',None)
    state.update(estado='CONFIRMADO',fin=stamp());save_operation_state(state_path,state)
    append_ledger(BASE/'estado/intentos.jsonl',{'clave':state['clave'],'estado':'CONFIRMADO','docid':docid,'fecha':stamp()})


def run(save=False,interactive=False,payload=None,progress=None,cancelled=None,duplicates_only=False):
    global ROUNDING_TOLERANCE
    report={'inicio':stamp(),'guardado_real':False,'modo':'GUARDAR' if save else 'SOLO_REVISAR','comprobantes':[]}
    invoices=[]
    def stage(message):
        if cancelled and cancelled():raise InterruptedError('Operación cancelada antes de procesar comprobantes.')
        report['paso_actual']=message
        print(message,flush=True)
        if progress:progress({'fase':'preparacion','mensaje':message})
    try:
        with exclusive_lock(BASE/'estado/bot.lock'):
            stage('Preparando el lote…')
            if payload is None:
                input_path=one_file(BASE/'entrada/cerecito','.json');input_hash=checksum(input_path)
                payload=json.loads(input_path.read_text(encoding='utf-8-sig'))
            else:
                input_path=None;input_hash=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
            sources={} if duplicates_only else source_index()
            invoices=deepcopy(payload['comprobantes'])
            keys=[i['clave'] for i in invoices]
            if not keys:raise ValueError('Lote vacío.')
            repeated={key for key,count in Counter(keys).items() if count>1}
            history=[]
            history_files=[]
            if not duplicates_only:
                history_files=sorted(p for p in (BASE/'entrada/zeta').glob('*.xlsx') if not p.name.startswith('~$'))
                if not history_files:raise ValueError('Importa un historico de Zeta (.xlsx).')
                for history_file in history_files:
                    rows,_=read_excel(history_file)
                    history.extend(rows)
            if duplicates_only and save:raise ValueError('La búsqueda previa no permite guardar.')
            input_files=([input_path] if input_path else [])+history_files+[BASE/'configuracion_zeta.json']+[p for p in (BASE/'entrada/xml').iterdir() if p.suffix.lower() in {'.xml','.zip'}]
            fingerprints={str(p):checksum(p) for p in input_files}
            # El Excel recién descargado decide duplicados del lote sin paginar.
            uncertain=unresolved_attempts(BASE/'entrada/migracion_anterior/estado/intentos.jsonl',
                                          BASE/'estado/intentos.jsonl')
            config=json.loads((BASE/'configuracion_zeta.json').read_text(encoding='utf-8'))
            ROUNDING_TOLERANCE=Decimal(str(config.get('tolerancia_total','1.00')))
            if not ROUNDING_TOLERANCE.is_finite() or not 0<=ROUNDING_TOLERANCE<=100:raise ValueError('Tolerancia inválida.')
            if save and not config.get('carga_lote',{}).get('habilitada'):raise ValueError('Carga del lote deshabilitada en configuración.')
            report.update(total=len(invoices),sha256Cerecito=input_hash)
            with sync_playwright() as pw:
                stage('Conectando con Chrome…')
                browser=connect_chrome(pw,config);page=choose_page(browser,config)
                page.set_default_timeout(15000)
                page.set_default_navigation_timeout(30000)
                from zeta_session import prepare_session
                stage('Abriendo la empresa en Zeta…')
                session_proof=prepare_session(page,config)
                wait_path(page,'/z.gestion.comprobantes.compras')
                if not isinstance(session_proof,dict) or session_proof.get('rut')!=config.get('empresa_rut'):
                    raise ValueError('La empresa elegida no coincide con la configuración del lote.')
                report['empresa_verificada']={**session_proof,'id':company_id(page),'fecha':stamp()}
                stage('Preparando la descarga del Excel de Zeta…')
                snapshot=download_batch_index(page,invoices,cancelled,progress=stage)
                report['indice_zeta']={k:v for k,v in snapshot.items() if k!='filas_por_numero'}
                stage('Excel listo. Comprobando las facturas del lote…')
                for number,invoice in enumerate(invoices,1):
                    if cancelled and cancelled():
                        report['cancelado']=True
                        break
                    key=invoice['clave'];item={'clave':key,'proveedor':invoice['proveedor']['nombre'],'numero':invoice['cfe']['numero'],'serie':invoice['cfe']['serie'],
                        'totalXML':invoice['cfe']['total'],'moneda':invoice['cfe']['moneda'],'formulario':invoice['zeta'].get('comprobante',''),
                        'centroCosto':invoice['zeta'].get('centroCosto') or '','estado':'REVISANDO','guardado_real':False}
                    report['comprobantes'].append(item);save_state(REPORT,report)
                    print(f'[{number}/{len(invoices)}] '+item['proveedor']+' '+key,flush=True)
                    try:
                        if key in repeated:
                            item.update(estado='BLOQUEADO_IDENTIDAD',motivo='Identidad repetida en el JSON.');continue
                        if date.fromisoformat(invoice['cfe']['fecha'])<search_window()[0]:
                            item.update(estado='FUERA_PERIODO_BUSQUEDA',motivo='Anterior al período habilitado: se omite sin buscar ni cargar.');continue
                        if date.fromisoformat(invoice['cfe']['fecha'])>search_window()[1]:
                            item.update(estado='BLOQUEADO_FECHA',motivo='Fecha futura: no se demuestra ausencia en el Excel actual.');continue
                        raw=str(invoice['cfe']['numero'])
                        if not raw.isdigit() or int(raw)==0:
                            item.update(estado='BLOQUEADO_IDENTIDAD',motivo='Número fiscal ausente, cero o inválido.');continue
                        invoice['cfe']['numero']=str(int(raw))
                        if invoice.get('excluido'):
                            item.update(estado='EXCLUIDO',motivo='Comprobante excluido en Cerecito.');continue
                        if str(invoice['cfe']['tipo']) in {'181','182','183'}:
                            item.update(estado='DOCUMENTO_NO_COMPRA',motivo='El XML es un remito o resguardo; no corresponde cargarlo como factura de compra.');continue
                        if not invoice['proveedor'].get('codigoZeta'):
                            item.update(estado='BLOQUEADO_IDENTIDAD',motivo='Elegí el proveedor para poder buscar esta factura en Zeta.');continue
                        if duplicates_only and str(invoice['cfe']['tipo']) not in {'111','112'}:
                            item.update(estado='BLOQUEADO_TIPO',motivo='Este tipo fiscal requiere una búsqueda específica. Se conserva visible para verificarlo.');continue
                        pending_state=incomplete_operation(key)
                        pending_id=(pending_state or {}).get('docid','')
                        can_resume=bool(save and pending_id and not pending_state.get('lineas_confirmadas'))
                        if not pending_state and key not in uncertain:
                            matches=batch_index_matches(invoice,snapshot)
                            if matches:
                                item['coincidencias_excel']=[dict(row,coincidencia=status,motivo=reason) for row,status,reason in matches]
                                item.update(estado='RESULTADOS_EN_ZETA_NO_CARGAR' if all(status=='seguro' for _,status,_ in matches) else 'BLOQUEADO_HISTORICO',
                                            motivo='El Excel actualizado de Zeta contiene una coincidencia. Revisá el comprobante antes de cargarlo.')
                                continue
                            absent,proof=True,[{'fuente':'excel_zeta_actualizado','archivo':snapshot['archivo'],
                                               'sha256':snapshot['sha256'],'desde':snapshot['desde'],'hasta':snapshot['hasta'],
                                               'numero':invoice['cfe']['numero'],'filas':[],'consulta_completa':True}]
                        else:
                            # Intentos interrumpidos: consulta limitada a la primera página.
                            absent,proof=absence(page,invoice,target_docid=pending_id,scan_all=can_resume)
                        item['consultas_zeta']=proof
                        if not absent:
                            exact=[r for p in proof for r in p['filas'] if r['number']==str(invoice['cfe']['numero']) and r['series']==invoice['cfe']['serie'] and r['supplier']==invoice['proveedor'].get('codigoZeta')]
                            if exact and (pending_state or key in uncertain):
                                if can_resume:
                                    item.update(guardado_parcial=True,docid=pending_id)
                                    if len(exact)==1 and exact[0].get('docid')==pending_id and proof[0].get('paginas',1)>1:
                                        # The edit link must be on the currently displayed page.
                                        _,located=absence(page,invoice,target_docid=pending_id)
                                        exact=[r for r in located[0]['filas'] if r.get('docid')==pending_id]
                                    if any(checksum(Path(path))!=digest for path,digest in fingerprints.items()):
                                        raise ValueError('Una entrada cambió antes de retomar la cabecera. Volvé a verificar el lote.')
                                    resumed=resume_empty_header(page,invoice,sources.get(key),pending_state,exact,report['empresa_verificada'])
                                    item.update(estado='CONFIRMADO',guardado_real=True,docid=resumed['docid'],totales=resumed['totales'],recuperado=True)
                                    report['guardado_real']=True
                                    page.goto(LIST,wait_until='load')
                                    continue
                                reason=('El intento ya tenía líneas confirmadas. Abrí ese ID en Zeta y compará el detalle con el XML.'
                                        if (pending_state or {}).get('lineas_confirmadas') else
                                        'Hay un intento interrumpido asociado. Revisá el detalle del comprobante en Zeta.')
                                item.update(estado='BLOQUEADO_INCIERTO',guardado_parcial=True,
                                    docid=(pending_state or {}).get('docid') or exact[0].get('docid',''),
                                    motivo=reason);continue
                            if str(invoice['cfe']['tipo']) == '112':
                                item['estado']='BLOQUEADO_COINCIDENCIAS'
                                item['motivo']='Hay un comprobante del proveedor con la misma serie y número. Confirmar que sea la nota de crédito, no una compra, antes de considerarla cargada.'
                            else:
                                item['estado']='RESULTADOS_EN_ZETA_NO_CARGAR' if exact else 'BLOQUEADO_COINCIDENCIAS'
                            if not exact:item['motivo']='La búsqueda devuelve registros que no identifican unívocamente este emisor, serie y número; revisar antes de cargar.'
                            continue
                        if duplicates_only:
                            item.update(estado='AUSENTE_VERIFICADO',motivo='Sin coincidencias en el Excel actualizado de Zeta. Continuá con la revisión.')
                            continue
                        if key in uncertain or pending_state:
                            item['recuperacion_intento']=reconcile_absent_attempt(
                                page,invoice,sources.get(key),pending_state,report['empresa_verificada'])
                            uncertain.discard(key)
                        if any(match_zeta(invoice,row)[0] in {'seguro','revisar'} for row in history):
                            item.update(estado='BLOQUEADO_HISTORICO',motivo='Posible registro en el Excel aunque no aparece en la consulta actual: revisar antes de recrear.');continue
                        try:
                            source=sources.get(key)
                            if not source:raise ValueError('Falta el XML original.')
                            prepared,plan,profile=plan_for(invoice,source)
                        except ValueError as error:
                            item.update(estado='BLOQUEADO_DATOS_O_FORMULARIO',motivo=str(error));continue
                        item.update(estado='APTO_PENDIENTE_GUARDADO',centroCosto=prepared['zeta']['centroCosto'])
                        if plan.get('ajusteRedondeo'):item['ajuste_redondeo_xml']=plan['ajusteRedondeo']
                        if not save:continue
                        state_path=BASE/operation_path(key)
                        if state_path.exists() and json.loads(state_path.read_text(encoding='utf-8')).get('estado')!='CONFIRMADO' and json.loads(state_path.read_text(encoding='utf-8')).get('guardado_iniciado'):
                            item.update(estado='BLOQUEADO_INCIERTO',motivo='Estado persistido con guardado iniciado.');continue
                        state={'clave':key,'sha256XML':plan['sha256XML'],'sha256CFE':source.get('sha256CFE'),'estado':'PREPARANDO','guardado_iniciado':False,'guardado_real':False,'lineas_confirmadas':[],'lineas_ignoradas':plan.get('lineasIgnoradas',[]),'plan':plan,'inicio':stamp()}
                        try:
                            # Reusar el Excel del lote; no repetir la búsqueda por páginas.
                            if batch_index_matches(prepared,snapshot):
                                raise ValueError('El Excel del lote contiene una coincidencia para este comprobante.')
                            if any(checksum(Path(path))!=digest for path,digest in fingerprints.items()):raise ValueError('Una entrada cambió durante el lote; no se guarda con datos mezclados.')
                            save_operation_state(state_path,state)
                            if interactive:
                                prepare_header(page,prepared,prepared['zeta']['comprobante'],
                                    confirm_supplier=lambda supplier,actual:confirm_supplier_locally(supplier,actual,fingerprints))
                            else:prepare_header(page,prepared,prepared['zeta']['comprobante'])
                            if any(checksum(Path(path))!=digest for path,digest in fingerprints.items()):
                                raise ValueError('Una entrada cambió antes de confirmar la cabecera; no se guarda.')
                            if company_id(page)!=report['empresa_verificada']['id']:raise ValueError('La empresa cambió antes de confirmar.')
                            save_invoice(page,prepared,plan,profile,state,state_path)
                            item.update(estado='CONFIRMADO',docid=state['docid'],guardado_real=True,totales=state['totales'],diferencias_redondeo=state.get('diferencias_redondeo',{}))
                            report['guardado_real']=True
                            page.goto(LIST,wait_until='load');wait_path(page,'/z.gestion.comprobantes.compras')
                        except Exception as error:
                            if state.get('estado')=='CONFIRMADO':
                                item.update(estado='CONFIRMADO',docid=state['docid'],guardado_real=True,totales=state['totales'],revision_posterior=str(error).splitlines()[0][:300])
                                report['guardado_real']=True
                                raise
                            state.update(estado='INCIERTO' if state['guardado_iniciado'] else 'BLOQUEADO',motivo=str(error).splitlines()[0][:300])
                            save_operation_state(state_path,state);item.update(estado=state['estado'],motivo=state['motivo'])
                            if state.get('guardado_real') or state.get('docid'):
                                item.update(guardado_parcial=True,docid=state.get('docid',''))
                            if state['guardado_iniciado']:
                                append_ledger(BASE/'estado/intentos.jsonl',{'clave':key,'estado':'INCIERTO','fecha':stamp()})
                                raise
                            item['estado']='BLOQUEADO_PREPARACION'
                            if isinstance(error,SupplierApprovalRequired):
                                item.update(estado='BLOQUEADO_CONFIRMACION_PROVEEDOR',proveedor_xml=error.supplier,proveedor_zeta=error.actual,
                                    motivo='Proveedor con RUT vacío en Zeta. Confirmá la relación en Cerecito y reintentá la verificación.')
                            raise
                    except Exception as error:
                        if item['estado'] not in {'CONFIRMADO','INCIERTO','BLOQUEADO_PREPARACION','BLOQUEADO_CONFIRMACION_PROVEEDOR'}:
                            item.update(estado='BLOQUEADO_ERROR',motivo=str(error).splitlines()[0][:300])
                        try:
                            item['recuperacion']=recover_list(page,report['empresa_verificada'],allow_company_id=True)
                        except Exception as recovery_error:
                            raise RuntimeError('La conexión o empresa no permite continuar: '+str(recovery_error).splitlines()[0][:200]) from recovery_error
                    finally:
                        item['resultado']=public_result(item)
                        print(item['resultado']+': '+item['proveedor']+' '+key,flush=True)
                        save_state(REPORT,report)
                        if progress:progress(deepcopy(item))
            report['resumen']=dict(Counter(i['estado'] for i in report['comprobantes']))
            blocked=sum(v for k,v in report['resumen'].items() if k.startswith('BLOQUEADO') or k=='INCIERTO')
            pending=report['resumen'].get('APTO_PENDIENTE_GUARDADO',0)
            report['estado']='LOTE_CON_BLOQUEADOS_O_PENDIENTES' if blocked or pending else 'LOTE_PROCESADO'
            report['resumen_resultados']=dict(Counter(i['resultado'] for i in report['comprobantes']))
            print('Resultado del lote: '+json.dumps(report['resumen_resultados'],ensure_ascii=False),flush=True)
            print('Detalle de pendientes: '+str((REPORT.parent/'carga.csv').resolve()),flush=True)
            return 0
    except Exception as error:
        present={i['clave'] for i in report['comprobantes']}
        for invoice in invoices:
            if invoice['clave'] not in present:
                report['comprobantes'].append({'clave':invoice['clave'],'proveedor':invoice.get('proveedor',{}).get('nombre',''),
                    'estado':'BLOQUEADO_SIN_CONEXION','resultado':'NO CARGADA','guardado_real':False,'motivo':'No se pudo continuar la conexión segura con Zeta.'})
        report.update(estado='DETENIDO',motivo=str(error).splitlines()[0][:300]);print('LOTE DETENIDO: '+report['motivo'],flush=True)
        return 1
    finally:
        report['fin']=stamp()
        report['resumen_resultados']=dict(Counter(i.get('resultado',public_result(i)) for i in report['comprobantes']))
        save_state(REPORT,report)
        with (REPORT.parent/'carga.csv').open('w',encoding='utf-8-sig',newline='') as file:
            fields=['resultado','estado','proveedor','clave','numero','totalXML','moneda','formulario','centroCosto','docid','motivo']
            writer=csv.DictWriter(file,fieldnames=fields,delimiter=';',extrasaction='ignore');writer.writeheader();writer.writerows(report['comprobantes'])
        print('Informe: '+str(REPORT.resolve()),flush=True)
        print('Resultado: '+str(write_report(report,invoices,REPORT.parent).resolve()),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--guardar',action='store_true')
    parser.add_argument('--confirmar-correlaciones',action='store_true',help='Permitir confirmación escrita de proveedores sin RUT antes de guardar.')
    args=parser.parse_args();raise SystemExit(run(args.guardar,args.confirmar_correlaciones))

