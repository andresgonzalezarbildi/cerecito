"""Lectura fiscal determinista de XML originales; nunca modifica Cerecito/Zeta."""

from runtime_paths import DATA_DIR, CODE_DIR, APP_DIR, APP_URL, company_rut, control_value, category_provider_rut
from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import re
from zipfile import ZipFile
import xml.etree.ElementTree as ET

CENT = Decimal('0.01')
PRECISION = Decimal('0.00001')
VAT_RATES = {'1':Decimal('0'), '2':Decimal('0.10'), '3':Decimal('0.22'), '11':Decimal('0'), '12':Decimal('0')}
VAT_LABELS = {'1':'Exento / no gravado', '2':'IVA 10%', '3':'IVA 22%', '5':'Entrega gratuita',
              '6':'No facturable (suma)', '7':'No facturable (resta)',
              '11':'Impuesto percibido', '12':'IVA en suspenso', '16':'Indicador fiscal 16'}


def validate_zeta_vat_choice(indicator, choice):
    if not isinstance(choice,str) or choice not in {'1','2','3'}:
        raise SourceError('Elegí Sin IVA, 10% o 22% para Zeta.')
    if indicator not in VAT_RATES or VAT_RATES[indicator]!=VAT_RATES[choice]:
        raise SourceError('El IVA elegido en Zeta cambia el impuesto del XML. Revisá la tasa de '+VAT_LABELS.get(indicator,indicator)+'.')


class SourceError(ValueError):
    pass


KNOWN_INDICATORS=set(VAT_RATES)|{'5','6','7'}


def validate_tax_treatments(choices):
    if not isinstance(choices,dict):raise SourceError('Tratamientos de IVA inválidos.')
    for indicator,rate in choices.items():
        if not isinstance(indicator,str) or not indicator.isdigit() or indicator in KNOWN_INDICATORS:
            raise SourceError('Solo se puede elegir el tratamiento de indicadores fiscales no reconocidos.')
        if not isinstance(rate,str) or rate not in {'1','2','3'}:
            raise SourceError('Elegí IVA 0%, 10% o 22%.')
    return choices


def apply_tax_treatments(source, choices):
    """Copia contable: conserva XML, hashes, totales e indicador original."""
    validate_tax_treatments(choices)
    result=deepcopy(source)
    for line in result['lineas']+result.get('descuentosRecargosGlobales',[]):
        original=str(line.get('indicadorIVAOriginal',line['indicadorIVA']))
        if original in choices:
            line['indicadorIVAOriginal']=original
            line['indicadorIVA']=choices[original]
    # En una factura íntegramente sin IVA, bruto y neto son el mismo importe.
    # Algunos emisores usan otra marca de MntBruto para ese tratamiento.
    monetary=[line for line in result['lineas'] if line['indicadorIVA'] not in {'5','6','7'} and decimal_value(line['monto'])!=0]
    if result['mntBruto'] not in {'0','1'} and monetary and all(
            line['indicadorIVA'] in VAT_RATES and VAT_RATES[line['indicadorIVA']]==0 for line in monetary
        ) and all(cents(result['totales'].get(key,'0'))==0 for key in ('ivaMin','ivaBas')):
        result['mntBrutoOriginal']=result['mntBruto']
        result['mntBruto']='0'
    return result


def child(parent, name, required=True):
    nodes = [] if parent is None else parent.findall('{*}' + name)
    if len(nodes) > 1 or (required and len(nodes) != 1):
        raise SourceError('Campo XML ausente o repetido: ' + name)
    return nodes[0] if nodes else None


def value(parent, name, default=None):
    node = child(parent, name, required=default is None)
    return (node.text or '').strip() if node is not None else default


def decimal_value(text):
    try:
        number = Decimal(str(text))
    except (InvalidOperation, ValueError):
        raise SourceError('Importe XML inválido.') from None
    if not number.is_finite():
        raise SourceError('Importe XML no finito.')
    return number


def cents(number):
    return decimal_value(number).quantize(CENT, rounding=ROUND_HALF_UP)


def envelope_recipient(root):
    """Contexto del sobre original; nunca tomar el receptor de otro CFE."""
    if root.tag.split('}')[-1] != 'EnvioCFE_entreEmpresas':
        return None
    cover = child(root, 'Caratula', required=False)
    if cover is None:
        return None
    return {'receptor': value(cover, 'RutReceptor', ''),
            'emisor': value(cover, 'RUCEmisor', '')}


def parse_xml(content, filename='', envelope_context=None):
    if len(content) > 8 * 1024 * 1024 or b'<!DOCTYPE' in content.upper() or b'<!ENTITY' in content.upper():
        raise SourceError('XML demasiado grande o con declaraciones de entidades.')
    root = ET.fromstring(content)
    nodes = [root] if root.tag.split('}')[-1] == 'CFE' else root.findall('.//{*}CFE')
    if len(nodes) != 1:
        raise SourceError('Se requiere un único CFE por XML.')
    headers = nodes[0].findall('.//{*}Encabezado')
    details = nodes[0].findall('.//{*}Detalle')
    if len(headers) != 1 or len(details) != 1:
        raise SourceError('Encabezado o detalle ausente/repetido.')
    header = headers[0]
    ident, emitter, totals = [child(header, tag) for tag in ('IdDoc','Emisor','Totales')]
    receiver = child(header, 'Receptor', required=False)
    rut = value(emitter,'RUCEmisor')
    if receiver is not None:
        target_rut = value(receiver,'DocRecep')
    else:
        context = envelope_context if envelope_context is not None else envelope_recipient(root)
        if not context or not re.fullmatch(r'\d{12}', context['receptor']):
            raise SourceError('Falta Receptor y no hay un RutReceptor válido en la carátula del envío.')
        if context['emisor'] != rut:
            raise SourceError('El emisor del CFE no coincide con la carátula del envío sin Receptor.')
        target_rut = context['receptor']
    kind, series, number = [value(ident,tag) for tag in ('TipoCFE','Serie','Nro')]
    if not re.fullmatch(r'\d{12}',rut) or not number.isdigit() or int(number) == 0 or not series:
        raise SourceError('Identidad fiscal incompleta.')
    fiscal = {name:str(decimal_value(value(totals,tag,'0'))) for name,tag in {
        'netoMin':'MntNetoIvaTasaMin','netoBas':'MntNetoIVATasaBasica',
        'noGravado':'MntNoGrv','exento':'MntExe','ivaMin':'MntIVATasaMin',
        'ivaBas':'MntIVATasaBasica','total':'MntTotal'}.items()}
    for name, tag in {'suspenso':'MntIVaenSusp', 'impuestoPercibido':'MntImpuestoPerc', 'pagar':'MntPagar',
                      'retenido':'MntTotRetenido','noFacturable':'MontoNF'}.items():
        amount=value(totals,tag,'')
        if amount:fiscal[name]=str(decimal_value(amount))
    retained=[{'codigo':value(node,'CodRet',''),'importe':str(decimal_value(value(node,'ValRetPerc')))}
              for node in totals.findall('{*}RetencPercep') if value(node,'ValRetPerc','')]
    items=[]
    for index,item in enumerate(details[0].findall('{*}Item')):
        if kind=='181' and nodes[0].find('{*}eRem') is not None:
            continue  # Remito observado: no contiene IVA ni importe de compra.
        if kind in {'181','182','183'} and child(item,'RetencPercep',required=False) is not None:
            # Resguardos: retenciones, no líneas de compra con IndFact/MontoItem.
            # Se conservan para conversión; preview_net_lines bloquea estos tipos.
            continue
        items.append({'indice':index,'linea':value(item,'NroLinDet'),
                      'descripcion':value(item,'NomItem',''), 'indicadorIVA':value(item,'IndFact'),
                      'monto':str(decimal_value(value(item,'MontoItem'))),
                      'cantidad':str(decimal_value(value(item,'Cantidad','1')))})
    references = []
    for ref in nodes[0].findall('.//{*}Referencia'):
        reference_number=value(ref,'NroCFERef','')
        legacy_number=value(ref,'NroDocRef','')
        if reference_number and legacy_number and reference_number.lstrip('0')!=legacy_number.lstrip('0'):
            raise SourceError('La referencia contiene números de comprobante contradictorios.')
        reference={
            'tipo': value(ref, 'TpoDocRef', ''),
            'serie': value(ref, 'Serie', ''),
            'numero': reference_number or legacy_number,
            'global': value(ref, 'IndGlobal', ''),
            'motivo': value(ref, 'RazonRef', ''),
        }
        if any(reference.values()):references.append(reference)
    global_adjustments=[]
    for section in nodes[0].findall('.//{*}DscRcgGlobal'):
        for adjustment in section.findall('{*}DRG_Item'):
            global_adjustments.append({'linea':value(adjustment,'NroLinDR'),
                'movimiento':value(adjustment,'TpoMovDR'),'tipo':value(adjustment,'TpoDR'),
                'valor':str(decimal_value(value(adjustment,'ValorDR'))),
                'indicadorIVA':value(adjustment,'IndFactDR',''),
                'descripcion':value(adjustment,'GlosaDR','')})
    return {'clave':'|'.join((rut,kind,series,str(int(number)))), 'archivo':filename,
            'sha256CFE':hashlib.sha256(ET.canonicalize(ET.tostring(nodes[0],encoding='unicode'),strip_text=True,rewrite_prefixes=True).encode('utf-8')).hexdigest(),
            'sha256XML':hashlib.sha256(content).hexdigest(),'rut':rut,'receptor':target_rut,
            'receptorOrigen':'cfe' if receiver is not None else 'caratula',
            'dirRecep':value(receiver,'DirRecep',''),
            'nombre':value(emitter,'RznSoc'),'tipo':kind,'serie':series,'numero':str(int(number)),
            'fecha':value(ident,'FchEmis'),'moneda':value(totals,'TpoMoneda','') if kind=='181' else value(totals,'TpoMoneda'),
            'tipoCambio':value(totals,'TpoCambio',''),'mntBruto':value(ident,'MntBruto','0'),'formaPagoXML':value(ident,'FmaPago',''),
            'ajustesGlobales':any(len(section) or (section.text or '').strip()
                                  for section in nodes[0].findall('.//{*}DscRcgGlobal')),
            'descuentosRecargosGlobales':global_adjustments,
            'retencionesPercepciones':retained,
            'totales':fiscal,'lineas':items,'referencias':references,
            'retencionesXML':ET.tostring(nodes[0],encoding='unicode') if kind in {'181','182','183'} else None,
            'alcance':'Identidad y consistencia fiscal; no verifica firma digital ni aceptación por DGI.'}


def read_xml_documents(content, filename=''):
    """Separa sobres; mantiene el hash y nombre del XML original para auditoría."""
    if len(content)>8*1024*1024 or b'<!DOCTYPE' in content.upper() or b'<!ENTITY' in content.upper():
        raise SourceError('XML demasiado grande o con declaraciones de entidades: '+filename)
    root=ET.fromstring(content)
    nodes=[root] if root.tag.split('}')[-1]=='CFE' else root.findall('.//{*}CFE')
    if not nodes:raise SourceError('XML sin CFE: '+filename)
    if len(nodes)>1000:raise SourceError('Demasiados CFE en el XML: '+filename)
    context = envelope_recipient(root)
    records=[]
    for index,node in enumerate(nodes):
        name=filename if len(nodes)==1 else filename+'#CFE-'+str(index+1)
        raw=content if len(nodes)==1 else ET.tostring(node,encoding='utf-8',xml_declaration=True)
        try:source=parse_xml(raw,name,envelope_context=context)
        except (SourceError,ET.ParseError) as error:
            raise SourceError(name+': '+str(error)) from error
        source.update(sha256XML=hashlib.sha256(content).hexdigest(),archivoXMLOriginal=filename,indiceCFE=index)
        records.append((raw,source))
    return records


def read_zip_documents(path):
    documents=[]
    seen={}
    with ZipFile(path) as archive:
        files=[i for i in archive.infolist() if i.filename.lower().endswith('.xml')]
        if len(files)>1000 or sum(i.file_size for i in files)>64*1024*1024:
            raise SourceError('ZIP excede los límites de lectura.')
        for info in files:
            if info.file_size>8*1024*1024:
                raise SourceError('XML excesivamente grande.')
            for raw,source in read_xml_documents(archive.read(info), info.filename):
                previous=seen.get(source['clave'])
                if previous:
                    if previous['sha256CFE']!=source['sha256CFE']:
                        raise SourceError('Dos CFE distintos comparten identidad: '+source['clave']+' ('+previous['archivo']+' / '+source['archivo']+')')
                    continue
                seen[source['clave']]=source
                documents.append((raw,source))
    return documents


def read_zip(path):
    return [source for raw,source in read_zip_documents(path)]


def can_ignore_line(line):
    amount=decimal_value(line['monto'])
    return (line['indicadorIVA'] in {'6','7'} or amount<=0 or
            (abs(amount)<=1 and re.match(r'^(?:redondeo\b|(?:ajuste|diferencia)\s+(?:(?:de|por)\s+)?redondeo\b)',
                                         line.get('descripcion','').strip(),re.I)))


def zero_line_indices(source):
    return [index for index,line in enumerate(source['lineas']) if decimal_value(line['monto'])==0]


def is_zero_collection(source):
    """Cobranza sin compra fiscal, aunque MntPagar sea distinto de cero."""
    totals=source['totales']
    monetary=[line for line in source['lineas'] if decimal_value(line['monto'])!=0]
    return (source['tipo']=='111' and decimal_value(totals['total'])==0 and bool(monetary)
            and not source.get('ajustesGlobales')
            and all(decimal_value(totals.get(key,'0'))==0 for key in
                    ('netoMin','netoBas','noGravado','exento','suspenso','impuestoPercibido','ivaMin','ivaBas'))
            and all(line['indicadorIVA'] in {'6','7'} for line in monetary))


def ignored_line_indices(source, invoice):
    indices=invoice.get('lineasIgnoradas',[])
    if not isinstance(indices,list) or any(type(index) is not int for index in indices) or len(set(indices))!=len(indices):
        raise SourceError('Selección de líneas ignoradas inválida.')
    for index in indices:
        if index<0 or index>=len(source['lineas']):
            raise SourceError('Línea ignorada fuera del XML.')
        if not can_ignore_line(source['lineas'][index]):
            raise SourceError('Solo se pueden ignorar líneas en cero, negativas, redondeos pequeños o no facturables.')
    included={index for line in invoice.get('lineas',[]) for index in line.get('origenes',[])}
    return sorted(set(indices) | (set(zero_line_indices(source))-included))


def valid_credit_note_reference(references):
    """No suponer una factura original cuando el CFE no la identifica."""
    for ref in references:
        number=str(ref.get('numero','')).strip()
        if (str(ref.get('global',''))=='1' and str(ref.get('motivo','')).strip()):
            return True
        if (str(ref.get('tipo','')).strip() and str(ref.get('serie','')).strip()
                and number.isdigit() and int(number)>0):
            return True
    return False


def non_monetary_line_indices(source):
    """CFE IndFact=5: entrega gratuita sin importe, no un IVA del 5%."""
    return [i for i,line in enumerate(source['lineas'])
            if str(line.get('indicadorIVA',''))=='5' and decimal_value(line.get('monto','0'))==0]


def rounding_line_indices(source, tolerance=Decimal('1.00')):
    """Omitir solo ajustes de redondeo identificables y de importe pequeño.

    Se conserva siempre la línea en el XML. El total del documento debe cuadrar
    dentro de la tolerancia configurada; no se omiten descuentos ordinarios.
    """
    limit = min(decimal_value(tolerance), Decimal('1.00'))
    if not limit.is_finite() or limit <= 0:
        return []
    result = []
    for index, line in enumerate(source.get('lineas', [])):
        description = str(line.get('descripcion', '')).strip().casefold()
        is_rounding = re.match(r'^(?:redondeo\b|(?:ajuste|diferencia)\s+(?:(?:de|por)\s+)?redondeo\b)', description)
        if not is_rounding or str(line.get('indicadorIVA', '')) not in {'1','2','3','6','7'}:
            continue
        amount = decimal_value(line.get('monto', '0'))
        if amount.is_finite() and Decimal('0') < abs(amount) <= limit:
            result.append(index)
    return result


def signed_global_nonbillable_amount(adjustment):
    """El movimiento determina el signo. Algunos emisores ya firman el descuento."""
    amount=decimal_value(adjustment['valor'])
    if adjustment['movimiento']=='D':
        return -abs(amount)
    return amount


def payable_rounding(source, indices, tolerance):
    totals=source['totales']
    fiscal=cents(totals['total'])
    delta=cents(totals.get('pagar',fiscal))-fiscal
    retained=cents(totals.get('retenido','0'))
    if delta and retained:
        components=source.get('retencionesPercepciones',[])
        declared=sum((cents(item['importe']) for item in components),Decimal(0))
        nf=cents(totals.get('noFacturable','0'))
        origins=[i for i in rounding_line_indices(source,Decimal('1')) if source['lineas'][i]['indicadorIVA'] in {'6','7'}]
        rounding=sum(((-abs(decimal_value(source['lineas'][i]['monto'])) if source['lineas'][i]['indicadorIVA']=='7'
                       else decimal_value(source['lineas'][i]['monto'])) for i in origins),Decimal(0))
        rounding+=sum((signed_global_nonbillable_amount(adj)
                       for adj in source.get('descuentosRecargosGlobales',[]) if adj['tipo']=='1' and adj['indicadorIVA'] in {'6','7'} and adj['movimiento'] in {'D','R'}),Decimal(0))
        if (not components or declared==abs(retained)) and abs(nf)<=1 and cents(rounding)==nf:
            for signed_retained in (abs(retained),-abs(retained)):
                if signed_retained+nf==delta:
                    return {'monto':str(delta),'origenes':origins,'tipo':'percepcion_retencion',
                            'descripcion':('Percepción' if signed_retained>0 else 'Retención')+(' y redondeo' if nf else ''),
                            'obligatorio':True,'retencionPercepcion':str(signed_retained),'redondeo':str(nf),
                            'componentesXML':components}
    if not delta:
        return None
    # Para diferencias no explicadas por el redondeo o la retención, conservar
    # los importes fiscales originales y representar la diferencia aparte.
    fallback={'monto':str(delta),'origenes':[],'tipo':'diferencia_importe_pagar',
              'descripcion':'Diferencia importe a pagar','obligatorio':True}
    if abs(delta)>min(tolerance,Decimal('1.00')):
        return fallback
    origins=[i for i in indices if source['lineas'][i]['indicadorIVA'] in {'6','7'}]
    amount=sum(((-abs(decimal_value(source['lineas'][i]['monto'])) if source['lineas'][i]['indicadorIVA']=='7'
                 else decimal_value(source['lineas'][i]['monto'])) for i in origins),Decimal(0))
    if origins and amount==delta:
        return {'monto':str(delta),'origenes':sorted(origins)}
    globals_nf=[g for g in source.get('descuentosRecargosGlobales',[])
                if g['indicadorIVA'] in {'6','7'} and g['tipo']=='1']
    global_amount=sum((signed_global_nonbillable_amount(g)
                       for g in globals_nf if g['movimiento'] in {'D','R'}),Decimal(0))
    if globals_nf and amount+global_amount==delta:
        return {'monto':str(delta),'origenes':sorted(origins),'ajustesGlobales':globals_nf}
    return fallback


def tax_breakdown(source, excluded):
    """Desglose para revisión con los importes fiscales del encabezado."""
    totals = source['totales']
    bases = {'1':cents(totals.get('noGravado','0'))+cents(totals.get('exento','0')),
             '2':cents(totals['netoMin']), '3':cents(totals['netoBas'])}
    taxes = {'1':Decimal(0), '2':cents(totals['ivaMin']), '3':cents(totals['ivaBas'])}
    indices = {}
    for index, line in enumerate(source['lineas']):
        if index not in excluded:
            indices.setdefault(line['indicadorIVA'], []).append(index)
    result = []
    for vat in sorted(indices, key=lambda v:(len(v),v)):
        origins = indices.get(vat,[])
        base, tax = bases.get(vat), taxes.get(vat)
        if vat in {'11','12'}:
            field={'11':'impuestoPercibido','12':'suspenso'}[vat]
            base = cents(totals[field]) if field in totals else sum(
                (decimal_value(source['lineas'][index]['monto']) for index in origins), Decimal(0))
            tax = Decimal(0)
        total = (base + tax) if base is not None else sum(
            (decimal_value(source['lineas'][index]['monto']) for index in origins), Decimal(0))
        if vat == '7':total=-abs(total)
        result.append({'iva':vat,'etiqueta':VAT_LABELS.get(vat,'Indicador fiscal '+vat),
                       'base':str(cents(base)) if base is not None else None,
                       'impuesto':str(cents(tax)) if tax is not None else None,
                       'importe':str(cents(total)),'origenes':origins})
    return result


def group_plan_by_vat(lines):
    groups = {}
    for line in lines:
        groups.setdefault(line['indicadorIVA'],[]).append(line)
    result = []
    # Check the special tax first in Zeta before entering any regular line.
    for vat, members in sorted(groups.items(),key=lambda item:(item[0]!='12',item[0])):
        if len({(line['tipoDestino'],line['codigoZeta'],line.get('ivaZeta')) for line in members}) != 1:
            raise SourceError('Elegí un solo destino e IVA en Zeta para el grupo '+VAT_LABELS[vat]+'.')
        net = cents(sum((decimal_value(line['netoPropuesto5Decimales']) for line in members), Decimal(0)))
        tax = cents(net*VAT_RATES[vat])
        original = str(sum((decimal_value(line['montoXML']) for line in members), Decimal(0)))
        suffix = {'1':'exento','2':'10%','3':'22%','11':'impuesto percibido','12':'IVA en suspenso'}[vat]
        family = re.sub(r'\s*[-–(/]?\s*(?:iva\s*)?(?:0\s*%|10\s*%|22\s*%|exent[oa]s?|(?:en\s+)?suspenso)\s*\)?$',
                        '', members[0]['descripcionZeta'], flags=re.I).strip()
        if family.isupper():family=family.capitalize()
        result.append(dict(members[0], origenes=[i for line in members for i in line['origenes']],
                           descripcionXML=' '.join(filter(None,(family,suffix))), cantidad='1', cantidadXML='1',
                           monto=original, montoXML=original,
                           netoPropuesto5Decimales=str(net.quantize(PRECISION)),
                           baseEsperada=str(net), ivaEsperado=str(tax), totalEsperado=str(net+tax)))
    return result


def apply_global_adjustments(source, lines, rounding_tolerance=Decimal('0')):
    """Distribuir ajustes por su IVA y conciliar con las bases fiscales finales."""
    adjustments=source.get('descuentosRecargosGlobales')
    if not adjustments:
        raise SourceError('Volvé a importar el ZIP para leer los descuentos y recargos globales.')
    groups={line['indicadorIVA']:line for line in lines}
    amounts={vat:decimal_value(line['netoPropuesto5Decimales']) for vat,line in groups.items()}
    before=dict(amounts)
    for adj in adjustments:
        movement,kind,vat=adj['movimiento'],adj['tipo'],adj['indicadorIVA']
        value_dr=decimal_value(adj['valor'])
        # Un descuento no facturable fijo (D / 1 / 7) puede venir con
        # signo negativo en ValorDR. El signo no se aplica dos veces.
        signed_nonbillable_discount=(movement=='D' and kind=='1' and vat=='7')
        if movement not in {'D','R'} or kind not in {'1','2'} or (value_dr<0 and not signed_nonbillable_discount):
            raise SourceError('Descuento o recargo global con movimiento, tipo o valor inválido.')
        if vat in {'6','7'}:
            if kind!='1':raise SourceError('Ajuste no facturable global porcentual sin base identificable.')
            continue
        eligible=[vat] if vat else [key for key in groups if key in {'1','2','3','12'}]
        if not eligible or any(key not in groups for key in eligible):
            raise SourceError('El ajuste global no identifica un grupo de IVA presente en la factura.')
        weights={key:max(Decimal(0),amounts[key])*(1+VAT_RATES[key] if source['mntBruto']=='1' else 1)
                 for key in eligible}
        total=sum(weights.values())
        if total<=0 and value_dr:raise SourceError('El ajuste global no tiene una base positiva para distribuir.')
        if kind=='2' and movement=='D' and value_dr>100:
            raise SourceError('Descuento global porcentual mayor al 100%.')
        remaining=value_dr
        for index,key in enumerate(eligible):
            if kind=='2':
                portion=weights[key]*value_dr/100
            elif index==len(eligible)-1:
                portion=remaining
            elif total:
                portion=(value_dr*weights[key]/total).quantize(PRECISION,rounding=ROUND_HALF_UP)
            else:
                portion=Decimal(0)
            if kind=='1':remaining-=portion
            if source['mntBruto']=='1':portion/=1+VAT_RATES[key]
            amounts[key]+=portion if movement=='R' else -portion
            if amounts[key]<0:raise SourceError('El descuento global deja una base negativa.')
    totals=source['totales']
    targets={'1':cents(totals.get('noGravado','0'))+cents(totals.get('exento','0')),
             '2':cents(totals['netoMin']),'3':cents(totals['netoBas']),
             '11':cents(totals.get('impuestoPercibido','0')),'12':cents(totals.get('suspenso','0'))}
    for key,line in groups.items():
        net=targets[key]
        computed=cents(amounts[key])
        difference=abs(computed-net)
        # Some UYU credit notes report the whole-peso amount as both the
        # non-taxed base and the fiscal total, without a separate rounding line.
        whole_peso_rounding=(
            set(groups)=={'1'} and source['tipo']=='112' and source['moneda']=='UYU'
            and net==computed.quantize(Decimal('1'),rounding=ROUND_HALF_UP)
            and net==cents(totals['total'])==cents(totals.get('pagar',totals['total']))
            and difference<=rounding_tolerance
        )
        if difference>Decimal('.02') and not whole_peso_rounding:
            raise SourceError('Los descuentos/recargos globales no reproducen la base XML de '+VAT_LABELS[key]+'.')
        tax=cents(net*VAT_RATES[key])
        line.update(netoPropuesto5Decimales=str(net.quantize(PRECISION)),
                    baseEsperada=str(net),ivaEsperado=str(tax),totalEsperado=str(net+tax))
    return [{'indicadorIVA':key,'baseAntes':str(cents(before[key])),
             'baseFinal':str(targets[key]),'ajusteNeto':str(targets[key]-cents(before[key]))} for key in groups]


def preview_net_lines(source, invoice, expected_receiver, rounding_tolerance=Decimal('0')):
    """Plan de importes a cinco decimales; no habilita escrituras ni inventa códigos.

    Admite exento y bases 10/22% con orígenes fiscales verificados.
    Los totales se verifican después de aplicar la agrupación solicitada.
    La regla de cálculo concreta de Zeta debe validarse aparte por formulario.
    """
    source=apply_tax_treatments(source,invoice.get('tratamientosIVA',{}))
    if source['receptor'] != expected_receiver:
        raise SourceError('El receptor del XML no es la empresa de Zeta.')
    if source['tipo'] not in {'111', '112'}:
        raise SourceError('Tipo CFE sin plan de compras validado: '+source['tipo'])
    if is_zero_collection(source):
        raise SourceError('Cobranza sin importe fiscal: se saltea automáticamente.')
    is_credit_note = source['tipo'] == '112'
    if is_credit_note and cents(source['totales']['total']) <= 0:
        raise SourceError('Nota de crédito sin monto fiscal positivo; requiere revisión antes de cargar.')
    if invoice.get('proveedor',{}).get('rut') != source['rut']:
        raise SourceError('El RUT correlacionado no coincide con el XML.')
    if source['clave'] != invoice.get('clave'):
        raise SourceError('El JSON y el XML identifican comprobantes diferentes.')
    for field in ('tipo','serie','numero','fecha','moneda'):
        actual=str(invoice['cfe'].get(field,''))
        if field=='numero' and actual.isdigit():
            actual=str(int(actual))
        if actual != source[field]:
            raise SourceError('Difiere '+field+' entre JSON y XML.')
    for field in ('netoMin','netoBas','ivaMin','ivaBas','total'):
        if cents(invoice['cfe'].get(field,'')) != cents(source['totales'][field]):
            raise SourceError('Difiere el total fiscal '+field+' entre JSON y XML.')
    if invoice['cfe'].get('noGravado') is not None and cents(invoice['cfe']['noGravado']) != cents(source['totales']['noGravado']):
        raise SourceError('Difiere el importe exento/no gravado entre JSON y XML.')
    if invoice['cfe'].get('impuestoPercibido') is not None and cents(invoice['cfe']['impuestoPercibido']) != cents(source['totales'].get('impuestoPercibido','0')):
        raise SourceError('Difiere el importe de impuesto percibido entre JSON y XML.')
    if source['mntBruto'] not in {'0','1'}:
        raise SourceError('Indicador de montos brutos aún no soportado.')
    manual_ignored=ignored_line_indices(source,invoice)
    included={index for line in invoice['lineas'] for index in line.get('origenes',[])}
    no_monetarias=[i for i in non_monetary_line_indices(source) if i not in included]
    auto_rounding=[i for i in rounding_line_indices(source,rounding_tolerance) if i not in manual_ignored and i not in included]
    assigned=sorted(set(manual_ignored) | set(no_monetarias) | set(auto_rounding))
    candidate=payable_rounding(source,rounding_line_indices(source,rounding_tolerance),rounding_tolerance)
    grouped=invoice.get('agruparPorIVA') is True or bool(source.get('ajustesGlobales')) or decimal_value(source['totales'].get('retenido','0'))!=0 or bool(candidate and candidate.get('obligatorio'))
    if source.get('ajustesGlobales') and any(source['lineas'][i]['indicadorIVA'] in VAT_RATES and decimal_value(source['lineas'][i]['monto'])!=0 for i in manual_ignored):
        raise SourceError('Volvé a incluir las líneas fiscales ignoradas para distribuir el descuento global completo.')
    result=[]
    bases=dict.fromkeys(VAT_RATES, Decimal(0))
    taxes=dict.fromkeys(VAT_RATES, Decimal(0))
    for line in invoice['lineas']:
        origins=line.get('origenes')
        if not isinstance(origins,list) or len(origins)!=1 or type(origins[0]) is not int:
            raise SourceError('Líneas agrupadas o sin origen: revisar el redondeo por línea.')
        index=origins[0]
        if index<0 or index>=len(source['lineas']) or index in assigned:
            raise SourceError('Origen de línea repetido o fuera del XML.')
        assigned.append(index)
        raw=source['lineas'][index]
        if str(line.get('indicadorIVA',''))!=raw['indicadorIVA']:
            raise SourceError('Indicador IVA distinto del XML.')
        indicator=raw['indicadorIVA']
        if indicator not in bases or (indicator in {'11','12'} and not grouped):
            raise SourceError('Indicador fiscal XML '+indicator+' sin plan validado; no corresponde modificarlo en Cerecito.')
        if 'ivaZeta' in line:
            validate_zeta_vat_choice(indicator,line['ivaZeta'])
        if not str(line.get('codigoZeta','')).strip() or not str(line.get('descripcionZeta','')).strip():
            raise SourceError('Falta código o descripción del artículo/concepto Zeta. Corregir en Correlaciones → Comprobantes.')
        if cents(line['monto'])!=cents(raw['monto']):
            raise SourceError('El importe original de Cerecito difiere del XML.')
        rate=VAT_RATES[indicator]
        original=decimal_value(raw['monto'])
        if not grouped and original < 0:
            raise SourceError('Agrupá por IVA para descontar las líneas negativas de su base e impuesto.')
        if not grouped and decimal_value(raw['cantidad']) <= 0:
            raise SourceError('La cantidad XML no es positiva. Agrupá por IVA para cargar el importe con cantidad uno.')
        net=(original/(1+rate) if source['mntBruto']=='1' else original).quantize(PRECISION,rounding=ROUND_HALF_UP)
        base=cents(net)
        tax=cents(net*rate)
        entry=deepcopy(line)
        if indicator=='11' and 'ivaZeta' not in entry:entry['ivaZeta']='1'
        entry.update(descripcionXML=raw['descripcion'],montoXML=str(original),cantidadXML=raw['cantidad'],netoPropuesto5Decimales=str(net),
                     baseEsperada=str(base),ivaEsperado=str(tax),totalEsperado=str(base+tax))
        result.append(entry)
    if set(assigned)!=set(range(len(source['lineas']))):
        raise SourceError('Hay líneas XML omitidas; no se completa el plan.')
    if not result:
        raise SourceError('El comprobante quedó sin líneas con importe para cargar.')
    adjustment=None
    applied_globals=[]
    if grouped:
        result=group_plan_by_vat(result)
        if source.get('ajustesGlobales'):
            applied_globals=apply_global_adjustments(source,result,rounding_tolerance)
        if 'pagar' in source['totales'] and cents(source['totales']['pagar'])!=cents(source['totales']['total']):
            load_rounding=invoice.get('cargarRedondeo') is True or bool(invoice.get('destinoRedondeo')) or bool(source.get('ajustesGlobales')) or bool(candidate and candidate.get('obligatorio'))
            if not load_rounding and candidate and abs(cents(source['totales']['pagar'])-cents(source['totales']['total']))<=rounding_tolerance:
                pass
            elif not candidate:
                raise SourceError('El importe a pagar difiere del total fiscal. Zeta requiere registrar el ajuste por separado para conservar ambos importes.')
            else:
                adjustment=candidate
                target=invoice.get('destinoRedondeo')
                if not target and (source.get('ajustesGlobales') or candidate.get('obligatorio')):
                    default_line=next((line for line in result if line['indicadorIVA']=='1'),result[0]) if candidate.get('tipo')=='diferencia_importe_pagar' else result[0]
                    target={key:default_line[key] for key in ('tipoDestino','codigoZeta','descripcionZeta')}
                if not isinstance(target,dict) or not str(target.get('codigoZeta','')).strip() or not str(target.get('descripcionZeta','')).strip():
                    raise SourceError('Elegí el destino del redondeo de '+adjustment['monto']+' en Agrupar por IVA.')
                if {line['tipoDestino'] for line in result}!={target.get('tipoDestino')}:
                    raise SourceError('El redondeo debe usar el mismo tipo de destino que el resto de la factura.')
    for line in result:
        bases[line['indicadorIVA']]+=decimal_value(line['baseEsperada'])
        taxes[line['indicadorIVA']]+=decimal_value(line['ivaEsperado'])
    expectations={'netoMin':bases['2'],'netoBas':bases['3'],'ivaMin':taxes['2'],'ivaBas':taxes['3']}
    suspended_total=cents(source['totales'].get('suspenso','0'))
    if bases['12']!=suspended_total:
        raise SourceError('El grupo de IVA en suspenso no reproduce el importe del encabezado XML. Volvé a importar el lote si falta el dato.')
    if bases['11']!=cents(source['totales'].get('impuestoPercibido','0')):
        raise SourceError('El grupo de impuesto percibido no reproduce el importe del encabezado XML. Volvé a importar el lote para leer MntImpuestoPerc.')
    exempt_total=cents(source['totales'].get('noGravado','0'))+cents(source['totales'].get('exento','0'))
    if abs(bases['1']-exempt_total)>rounding_tolerance:
        raise SourceError('El importe exento/no gravado de las líneas no reproduce los totales XML.')
    if any(abs(cents(source['totales'][key])-computed)>rounding_tolerance for key,computed in expectations.items()):
        raise SourceError('El redondeo por línea no reproduce las bases/IVA del XML.')
    if abs(sum(bases.values())+sum(taxes.values())-cents(source['totales']['total']))>rounding_tolerance:
        raise SourceError('El total calculado difiere '+str(sum(bases.values())+sum(taxes.values())-cents(source['totales']['total']))+'; tolerancia por comprobante '+str(rounding_tolerance)+'. Revisá las líneas y el XML.')
    differences={key:str(computed-cents(source['totales'][key])) for key,computed in expectations.items() if computed!=cents(source['totales'][key])}
    total_difference=sum(bases.values())+sum(taxes.values())-cents(source['totales']['total'])
    if total_difference:
        if adjustment and adjustment.get('tipo')=='diferencia_importe_pagar':
            raise SourceError('Las líneas fiscales deben cuadrar con el total XML antes de añadir la diferencia del importe a pagar.')
        differences['total']=str(total_difference)
    if bases['1']!=exempt_total:differences['exento']=str(bases['1']-exempt_total)
    plan={'clave':source['clave'],'sha256XML':source['sha256XML'],'mntBruto':source['mntBruto'],
            'mntBrutoOriginal':source.get('mntBrutoOriginal',source['mntBruto']),
            'agrupadoPorIVA':grouped,
            'tipoOperacion':'nota_credito_compra' if is_credit_note else 'compra',
            'signoContable':-1 if is_credit_note else 1,
            'referencias':source.get('referencias', []),
            'diferenciasAceptadas':differences,'toleranciaRedondeo':str(rounding_tolerance),
            'lineasIgnoradas':manual_ignored,
            'lineasNoMonetarias':no_monetarias,
            'lineasRedondeo':auto_rounding,
            'totalesXML':{'neto':str(sum((cents(source['totales'].get(k,'0')) for k in ('netoMin','netoBas','noGravado','exento','suspenso','impuestoPercibido')),Decimal(0))),
                          'iva':str(cents(source['totales']['ivaMin'])+cents(source['totales']['ivaBas'])),
                          'total':source['totales']['total']},
            'lineas':result,'totales':{**{k:str(v) for k,v in expectations.items()},'noGravado':str(bases['1'])},
            'ajustesGlobalesAplicados':applied_globals,
            'tratamientosIVA':dict(invoice.get('tratamientosIVA',{})),
            'total':source['totales']['total'],'guardar_habilitado':False,
            'pendiente':'Validar selección contable y redondeo de Zeta por formulario. Requiere autorización antes de guardar factura real.'}
    if adjustment:
        amount=decimal_value(adjustment['monto'])
        result.append(dict(target,esRedondeo=True,origenes=adjustment['origenes'],indicadorIVA='1',ivaZeta='1',
                           descripcionXML=adjustment.get('descripcion','Redondeo'),cantidadXML='1',montoXML=str(amount),
                           netoPropuesto5Decimales=str(amount.quantize(PRECISION)),
                           baseEsperada=str(amount),ivaEsperado='0.00',totalEsperado=str(amount)))
        plan['ajusteRedondeo']=adjustment
        if adjustment.get('obligatorio'):plan['ajusteNoGravado']=adjustment
        plan['totalesZeta']={**plan['totalesXML'],
                           'neto':str(decimal_value(plan['totalesXML']['neto'])+amount),
                           'total':str(cents(source['totales']['pagar']))}
    if grouped and differences:
        # La omisión autorizada conserva XML y diferencia. En Zeta se exige
        # exactamente el total de las líneas que efectivamente se van a cargar.
        net=sum(bases.values())+(decimal_value(adjustment['monto']) if adjustment else Decimal(0))
        tax=sum(taxes.values())
        plan['totalesZeta']={'neto':str(net),'iva':str(tax),'total':str(net+tax)}
    return plan
