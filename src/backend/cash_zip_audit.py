"""Cruce local de los reportes de Zeta con los movimientos y CFE de Cerecito."""
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
import re
from zipfile import BadZipFile, ZipFile

from playwright.sync_api import sync_playwright

from cash_audit import EXPORTS, open_export_listing, read_export
from cash_execution import ZETA_TIMEOUT_MS, ReviewRequired, execute_approved, execution_events, filtered_rows
from cash_movements import BANK_ACCOUNTS, folded, review_movements
from chrome_connection import choose_page, connect_chrome
from conciliar import amount, cfe_kind, credit_kind, currency, match_zeta, number, read_excel, supplier_match
from process_locks import process_lock
from zeta_export import validate_export
from zeta_session import PURCHASES


REPORTS = {op: label for op, (_, label, _) in EXPORTS.items()} | {'purchase': 'Compras'}
KINDS = {'receipt': 'recibo de pago', 'cash': 'egreso de caja', 'bank': 'egreso bancario'}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_zip(content):
    files = {}
    months = set()
    try:
        with ZipFile(BytesIO(content)) as archive:
            for op, label in REPORTS.items():
                matches = [(entry, re.fullmatch(rf'{label}-(\d{{4}}-\d{{2}})\.xlsx', entry.filename))
                           for entry in archive.infolist()]
                matches = [(entry, match[1]) for entry, match in matches if match]
                if len(matches) != 1:
                    raise ValueError(f'El ZIP debe incluir un único Excel de {label} generado por Cerecito.')
                entry, month = matches[0]
                if entry.file_size > 25 * 1024 * 1024:
                    raise ValueError(f'El Excel de {label} supera los 25 MB.')
                files[op] = BytesIO(archive.read(entry))
                months.add(month)
    except (BadZipFile, RuntimeError) as error:
        raise ValueError('No se pudo leer el ZIP de reportes de Zeta.') from error
    if len(months) != 1:
        raise ValueError('Los cuatro Excel deben corresponder al mismo mes.')
    start = date.fromisoformat(months.pop() + '-01')
    end = start.replace(day=monthrange(start.year, start.month)[1])
    start, end = start.isoformat(), end.isoformat()
    reports = {}
    for op, file in files.items():
        if op == 'purchase':
            validate_export(file, start=start, end=end)
            reports[op], sheets = read_excel(file, allow_empty=True)
            if any(sheet['fecha_desde_filtro'] not in ('', start) for sheet in sheets):
                raise ValueError('El período del Excel de Compras difiere del mes del ZIP.')
        else:
            reports[op] = read_export(file, EXPORTS[op][2], start, end)
    return start, end, reports


def references(op, candidates):
    rows = candidates[:8]
    if op == 'purchase':
        refs = [f"{row['serie'] + '/' if row['serie'] else ''}{row['numero']} · {row['origen']}" for row in rows]
    else:
        refs = [f"{'Nº ' + row['number'] + ' · ' if row['number'] else ''}fila {row['row']}" for row in rows]
    if len(candidates) > len(rows):
        refs.append(f'{len(candidates) - len(rows)} filas más')
    return refs


def outcome(row, status, detail, candidates=()):
    return dict(row, status=status, detail=detail, documents=references(row['report'], candidates))


def purchase_result(invoice, reports):
    source, payload = invoice['source'], invoice['payload']
    row = dict(key='purchase:' + invoice['key'], report='purchase', date=source['fecha'],
               name=source['nombre'], account='', amount=str(source['totales']['total']),
               currency=currency(source['moneda']), source=f"{source['serie']}/{source['numero']}",
               query=source['numero'], invoice_key=invoice['key'])
    ranked = [(candidate, *match_zeta(payload, candidate)) for candidate in reports
              if candidate['numero'] in (number(source['numero']), '0')]
    matches = [(candidate, reason) for candidate, strength, reason in ranked if strength != 'diferente']
    same = [(candidate, reason) for candidate, reason in matches
            if candidate['numero'] != '0' and supplier_match(payload, candidate)[0] is True]
    if len(same) > 1:
        return outcome(row, 'Posible duplicado', 'Hay varias compras con el mismo proveedor y número.',
                       [candidate for candidate, _ in same])
    if len(same) == 1:
        candidate, reason = same[0]
        mismatch = []
        expected_kind = cfe_kind(source['tipo'])
        recorded_kind = credit_kind(candidate['tipo'])
        if expected_kind and recorded_kind and expected_kind != recorded_kind:
            mismatch.append('tipo')
        if amount(row['amount']) != amount(candidate['total']):
            mismatch.append(f"importe en Zeta {candidate['total']}")
        if row['currency'] != candidate['moneda']:
            mismatch.append(f"moneda en Zeta {candidate['moneda']}")
        if row['date'] != candidate['fecha']:
            mismatch.append(f"fecha en Zeta {candidate['fecha']}")
        if mismatch:
            return outcome(dict(row, zeta_date=candidate['fecha']), 'Mal cargado',
                           'Coinciden proveedor y número. Difiere ' + ', '.join(mismatch) + '.', [candidate])
        if len(matches) == 1 and expected_kind and recorded_kind:
            return outcome(row, 'Bien', 'Coinciden los campos disponibles en el ZIP.', [candidate])
    if matches:
        return outcome(row, 'Revisar', matches[0][1], [candidate for candidate, _ in matches])
    return outcome(row, 'Faltante', 'No hay coincidencias para este CFE en Compras del ZIP.')


def movement_result(item, reports, catalog, completed):
    plan = item['review'].get('plan')
    op = plan.get('operation', 'receipt') if plan else ('cash' if item['account'].startswith('caja ') else 'bank')
    if op not in KINDS:
        return None
    amount_value = amount(plan['amount'] if plan else item['amount'])
    account = plan['account'] if plan else BANK_ACCOUNTS.get(item['account'], item['sheet'])
    ccy = plan['currency'] if plan else item['currency']
    supplier = catalog.get(('supplier', plan.get('supplier'))) if plan else None
    concept = catalog.get(('concept', plan.get('concept_code'))) if plan else None
    identity = supplier if op == 'receipt' else account if op == 'bank' else concept
    query = supplier if op == 'receipt' else plan.get('description', item['concept']) if plan else item['concept']
    row = dict(key='cash:' + item['id'], report=op, date=item['date'], name=supplier or item['concept'],
               account=account, amount=str(amount_value), currency=ccy, query=query or '',
               source=f"{item['sheet']} · fila {item['row']}")
    kind = KINDS[op]
    if item['direction'] == 'in':
        kind = kind.replace('egreso', 'ingreso', 1)
    candidates = [entry for entry in reports[op] if entry['kind'] == kind]
    same_day = [entry for entry in candidates if entry['date'] == row['date']]
    nearby = [entry for entry in same_day if identity and entry['identity'] == folded(identity)]
    exact = [entry for entry in nearby if entry['currency'] == ccy and entry['amount'] == amount_value]
    if len(exact) > 1:
        return outcome(row, 'Posible duplicado', 'Hay varios comprobantes con los mismos datos en el ZIP.', exact)
    if exact:
        if op == 'receipt' and account != 'Caja Principal':
            bank = [entry for entry in reports['bank'] if entry['date'] == row['date'] and
                    entry['kind'] == KINDS['bank'] and entry['identity'] == folded(account) and
                    entry['currency'] == ccy and entry['amount'] == amount_value]
            if len(bank) != 1:
                return outcome(row, 'Revisar', 'El recibo figura en el ZIP. Revisá en Zeta el débito vinculado.', exact)
        return outcome(dict(row, export_row=exact[0]['row']), 'Bien',
                       'Coinciden los campos disponibles en el ZIP.', exact)
    if not plan or not identity:
        row['needs_plan'] = not plan and item['review'].get('group', item['group']) in {'review', 'supplier', 'other'}
        possible = [entry for entry in same_day if entry['currency'] == ccy and entry['amount'] == amount_value]
        if possible:
            return outcome(row, 'Revisar', 'Coinciden fecha e importe. Revisá la cuenta o el concepto en Zeta.', possible)
        if not item['marked_green'] and not item['review'].get('skipped') and identity and not nearby:
            return outcome(row, 'Faltante', 'No figura un movimiento de esa cuenta y fecha en el ZIP.')
        return outcome(row, 'Revisar', 'Sin coincidencia por fecha e importe. Revisá el movimiento y su clasificación.')
    amount_matches = [entry for entry in same_day if entry['currency'] == ccy and entry['amount'] == amount_value]
    # Una cuenta o un concepto genérico no identifica por sí solo un egreso.
    similar = [entry for entry in nearby if entry['amount'] == amount_value or op == 'receipt']
    if len(similar) == 1 and op == 'receipt' and len(nearby) == 1:
        candidate = similar[0]
        return outcome(row, 'Mal cargado',
                       f"Posible diferencia en el recibo del proveedor. En Zeta {candidate['amount']} {candidate['currency']}.",
                       similar)
    if similar or amount_matches or nearby:
        return outcome(row, 'Revisar', 'Hay comprobantes parecidos. Compará la cuenta, el concepto o la moneda.',
                       similar or amount_matches or nearby)
    issued = date.fromisoformat(row['date'])
    nearby_dates = [entry for entry in candidates if entry['identity'] == folded(identity) and entry['currency'] == ccy
                    and entry['amount'] == amount_value
                    and 0 < abs((date.fromisoformat(entry['date']) - issued).days) <= 3]
    if nearby_dates:
        target = dict(row, zeta_date=nearby_dates[0]['date']) if len(nearby_dates) == 1 else row
        return outcome(target, 'Revisar', 'Hay comprobantes del mismo importe con una fecha cercana.', nearby_dates)
    if (item['marked_green'] or (plan.get('individual_fee') and item.get('colors'))
            or item['id'] in completed or item['review'].get('skipped')):
        return outcome(row, 'Revisar', 'Sin coincidencia en el ZIP. La planilla o el historial requiere revisión en Zeta.')
    if item['date'] <= date.today().isoformat():
        row['expected_movement'] = {key: item[key] for key in ('id', 'date', 'review')}
    return outcome(row, 'Faltante', 'Sin coincidencia en el reporte correspondiente del ZIP.')


def possible_duplicates(reports):
    for op, entries in reports.items():
        grouped = defaultdict(list)
        for entry in entries:
            if op == 'purchase':
                if entry['numero'] == '0':
                    continue
                key = (entry['fecha'], entry['nombre'], entry['numero'], entry['serie'],
                       credit_kind(entry['tipo']), entry['total'], entry['moneda'])
            else:
                key = (entry['date'], entry['identity'], entry['kind'], entry['currency'],
                       str(entry['amount']), entry['description'])
            grouped[key].append(entry)
        for key, matches in grouped.items():
            if len(matches) < 2:
                continue
            sample = matches[0]
            purchase = op == 'purchase'
            row = dict(key='duplicate:' + digest((op, key)), report=op, date=key[0], name=key[1],
                       amount=sample['total'] if purchase else str(sample['amount']),
                       currency=sample['moneda'] if purchase else sample['currency'], account='',
                       query=sample['numero'] if purchase else '', source=REPORTS[op] + ' de Zeta')
            yield outcome(row, 'Posible duplicado',
                          f'{len(matches)} filas tienen los mismos campos en el ZIP. Confirmá si son operaciones distintas.',
                          matches)


def audit_zip(store, content):
    start, end, reports = read_zip(content)
    company = store.company()
    with process_lock(store.directory / 'estado/bot.lock'):
        store.assert_idle()
        review = review_movements(store)
        catalog = {(row['kind'], row['code']): row['name'] for row in store.catalog()}
        completed = {event['movement_id'] for event in execution_events(store, company)
                     if event['action'] != 'execution_error'}
        completed.update(review['covered_fee_rows'])
        movements = [item for item in review['movements'] if start <= item['date'] <= end
                     and not item.get('fee_group')]
        invoices = [invoice for invoice in store.invoices() if start <= invoice['source']['fecha'] <= end
                    and invoice['state'] not in {'non_invoice', 'skipped'}]
        rows = [purchase_result(invoice, reports['purchase']) for invoice in invoices]
        for item in movements:
            row = movement_result(item, reports, catalog, completed)
            if row:
                rows.append(row)
        claimed = Counter((row['report'], row['export_row']) for row in rows if 'export_row' in row)
        for row in rows:
            if 'export_row' in row and claimed[row['report'], row['export_row']] > 1:
                row.update(status='Posible duplicado', detail='La fila del ZIP coincide con más de un movimiento local.')
        rows.extend(possible_duplicates(reports))
        rows.sort(key=lambda row: (row['status'] == 'Bien', row['date'], row['key']))
        audit_id = digest([sha256(content).hexdigest(), rows])
        report = dict(rows=rows, start=start, end=end, audit_id=audit_id,
                      sources=dict(movements=len(movements), invoices=len(invoices)))
        with store.connect() as db:
            events = [json.loads(event['details']) for event in db.execute(
                "SELECT details FROM cash_events WHERE company=? AND movement_id=? "
                "AND action='zip_audit_decision' ORDER BY rowid", (company, audit_id))]
            if not db.execute("SELECT 1 FROM cash_events WHERE company=? AND movement_id=? AND action='zip_audit'",
                              (company, audit_id)).fetchone():
                db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'zip_audit',?)",
                           (company, audit_id, json.dumps(report, ensure_ascii=False)))
        report['decisions'] = {event['key']: event['choice'] for event in events}
    return report


def decide_zip_issue(store, audit_id, key, choice):
    if choice not in {'leave', 'correct', 'load'}:
        raise ValueError('Elegí qué hacer con la diferencia.')
    company = store.company()
    with store.connect() as db:
        record = db.execute("SELECT details FROM cash_events WHERE company=? AND movement_id=? AND action='zip_audit'",
                            (company, audit_id)).fetchone()
    if not record:
        raise ValueError('Volvé a comparar el ZIP antes de corregir.')
    item = next((row for row in json.loads(record['details'])['rows'] if row['key'] == key), None)
    if not item or item['status'] == 'Bien':
        raise ValueError('No se encontró la diferencia en este control.')
    if choice == 'load':
        expected = item.get('expected_movement')
        if not expected:
            raise ValueError('Revisá el comprobante en Zeta antes de cargarlo.')
        execution = execute_approved(store, [expected['id']], expected_movement=expected)
        if execution.get('error') or execution.get('requires_review'):
            raise ValueError(execution.get('error') or 'Zeta requiere revisar este movimiento antes de completar la carga.')
        if not any(event['movement_id'] == expected['id'] and event['action'] == 'verified'
                   for event in execution_events(store, company)):
            raise ValueError('La carga quedó pendiente de verificar en Zeta.')
        message = 'Movimiento verificado en Zeta.'
    elif choice == 'correct':
        listing = PURCHASES if item['report'] == 'purchase' else EXPORTS[item['report']][0]
        config = json.loads((store.directory / 'configuracion_zeta.json').read_text(encoding='utf-8-sig'))
        with process_lock(store.directory / 'estado/bot.lock'):
            store.assert_idle()
            with sync_playwright() as pw:
                endpoint = config.get('chrome', {}).get('endpoint') or 'http://127.0.0.1:9223'
                page = choose_page(connect_chrome(pw, config, endpoint=endpoint), config)
                page.set_default_timeout(ZETA_TIMEOUT_MS)
                open_export_listing(page, listing, REPORTS[item['report']], config, company)
                day = date.fromisoformat(item.get('zeta_date') or item['date']).strftime('%d/%m/%y')
                try:
                    filtered_rows(page, listing, day, item['query'], ['DOCID'])
                except ReviewRequired:
                    # Dejar abierta la lista filtrada aunque tenga varias páginas.
                    pass
                page.bring_to_front()
        message = 'Listado abierto en Zeta para revisar y corregir.'
    else:
        message = 'Decisión guardada.'
    with store.connect() as db:
        db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'zip_audit_decision',?)",
                   (company, audit_id, json.dumps(dict(key=key, choice=choice))))
    return dict(choice=choice, message=message)
