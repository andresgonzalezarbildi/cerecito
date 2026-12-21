"""Cruce local de los reportes de Zeta con los movimientos y CFE de Cerecito."""
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date
from io import BytesIO
import re
from textwrap import wrap
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from cash_audit import EXPORTS, export_period, read_export
from cash_execution import execution_events
from cash_movements import BANK_ACCOUNTS, folded, review_movements
from conciliar import amount, cfe_kind, credit_kind, currency, match_zeta, number, read_excel, supplier_match
from process_locks import process_lock
from zeta_export import validate_export


REPORTS = {op: label for op, (_, label, _) in EXPORTS.items()} | {'purchase': 'Compras'}
KINDS = {'receipt': 'recibo de pago', 'cash': 'egreso de caja', 'bank': 'egreso bancario'}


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
    first = date.fromisoformat(months.pop() + '-01')
    month_end = first.replace(day=monthrange(first.year, first.month)[1]).isoformat()
    start = first.isoformat()
    periods = set()
    for op, file in files.items():
        try:
            periods.add(export_period(file))
        except ValueError as error:
            raise ValueError(f'{REPORTS[op]}. {error}') from error
    if len(periods) != 1:
        raise ValueError('Los cuatro Excel deben cubrir el mismo período.')
    beginning, end = periods.pop()
    if beginning != start or end > month_end:
        raise ValueError('Los cuatro Excel deben comenzar el primer día del mes del ZIP.')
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


def zeta_movements(op, candidates):
    movements = []
    for row in candidates:
        if op == 'purchase':
            reference = '/'.join(part for part in (row['serie'], row['numero']) if part)
            movements.append(dict(reference=f"{reference} · {row['origen']}", date=row['fecha'],
                                  name=row['nombre'], amount=row['total'], currency=row['moneda']))
        else:
            reference = f"Nº {row['number']} · " if row['number'] else ''
            movements.append(dict(reference=f"{REPORTS[op]} · {reference}fila {row['row']}", date=row['date'],
                                  name=row['identity'], amount=row['amount'], currency=row['currency']))
    return movements


def outcome(row, status, detail, candidates=()):
    return dict(row, status=status, detail=detail, zeta=zeta_movements(row['report'], candidates))


def purchase_result(invoice, reports):
    source, payload = invoice['source'], invoice['payload']
    row = dict(report='purchase', date=source['fecha'], name=source['nombre'], account='',
               amount=source['totales']['total'], currency=currency(source['moneda']),
               source=f"CFE {source['serie']}/{source['numero']} · RUT {source['rut']}")
    ranked = [(candidate, *match_zeta(payload, candidate)) for candidate in reports
              if candidate['numero'] in (number(source['numero']), '0')]
    matches = [(candidate, reason) for candidate, strength, reason in ranked if strength != 'diferente']
    same = [(candidate, reason) for candidate, reason in matches
            if candidate['numero'] != '0' and supplier_match(payload, candidate)[0] is True]
    if len(same) > 1:
        return outcome(row, 'Posible duplicado', 'Hay varias compras con el mismo proveedor y número.',
                       [candidate for candidate, _ in same])
    if len(same) == 1:
        candidate, _ = same[0]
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
            return outcome(row, 'Mal cargado',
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
    row = dict(report=op, date=item['date'], name=item['concept'], account=account,
               amount=amount_value, currency=ccy, source=f"{item['sheet']} · fila {item['row']}")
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
                issue = outcome(row, 'Revisar', 'El recibo figura en el ZIP. Revisá en Zeta el débito vinculado.', exact)
                issue['zeta'].extend(zeta_movements('bank', bank))
                return issue
        return outcome(dict(row, export_row=exact[0]['row']), 'Bien',
                       'Coinciden los campos disponibles en el ZIP.', exact)
    if not plan or not identity:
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
        return outcome(row, 'Revisar', 'Hay comprobantes del mismo importe con una fecha cercana.', nearby_dates)
    if (item['marked_green'] or (plan.get('individual_fee') and item.get('colors'))
            or item['id'] in completed or item['review'].get('skipped')):
        return outcome(row, 'Revisar', 'Sin coincidencia en el ZIP. La planilla o el historial requiere revisión en Zeta.')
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
        for matches in grouped.values():
            if len(matches) < 2:
                continue
            row = dict(report=op, date='', name='', amount=None, currency='', account='',
                       source=REPORTS[op] + ' de Zeta')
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
                     if event['action'] not in {'execution_error', 'preflight_review'}}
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
        checked = Counter(row['report'] for row in rows)
        rows.extend(possible_duplicates(reports))
    return start, end, rows, checked


def audit_workbook(store, content):
    start, end, rows, checked = audit_zip(store, content)
    workbook = Workbook()
    workbook.remove(workbook.active)
    headings = ('Tipo de error', 'Referencia de origen', 'Fecha de origen', 'Movimiento de origen',
                'Cuenta de origen', 'Importe de origen', 'Moneda', 'Referencia en Zeta', 'Fecha en Zeta',
                'Movimiento en Zeta', 'Importe en Zeta', 'Moneda', 'Detalle')
    widths = (23, 31, 15, 34, 22, 19, 10, 29, 15, 33, 18, 10, 64)
    header_fill = PatternFill('solid', fgColor='205D4B')
    group_fill = PatternFill('solid', fgColor='EAF3ED')
    for op in ('cash', 'bank', 'purchase', 'receipt'):
        sheet = workbook.create_sheet(REPORTS[op])
        sheet.sheet_properties.outlinePr.summaryBelow = False
        sheet.sheet_view.showGridLines = False
        sheet.freeze_panes = 'C4'
        sheet.append([REPORTS[op], f'{start} a {end}'])
        sheet.append(['Expandí cada tipo de error con el signo +.',
                      f'Origen comparado · {checked[op]} movimientos' if checked[op]
                      else 'Sin movimientos de origen para comparar.'])
        sheet.append(headings)
        sheet['A1'].font = Font(bold=True, size=14, color='205D4B')
        for column, width in enumerate(widths, 1):
            sheet.column_dimensions[get_column_letter(column)].width = width
        for cell in sheet[3]:
            cell.fill = header_fill
            cell.font = Font(bold=True, color='FFFFFF')
        issues = [row for row in rows if row['report'] == op and row['status'] != 'Bien']
        if not issues:
            sheet.append(['Sin diferencias detectadas' if checked[op] else 'Sin posibles duplicados en el ZIP'])
        for status in ('Faltante', 'Mal cargado', 'Posible duplicado', 'Revisar'):
            cases = [row for row in issues if row['status'] == status]
            if not cases:
                continue
            sheet.append([status, f'{len(cases)} caso' if len(cases) == 1 else f'{len(cases)} casos'])
            heading_row = sheet.max_row
            for cell in sheet[heading_row]:
                cell.fill = group_fill
                cell.font = Font(bold=True, color='205D4B')
            for case in sorted(cases, key=lambda row: (row['date'], row['source'], row['name'])):
                for movement in case['zeta'] or [{}]:
                    append_issue(sheet, case, movement)
            sheet.row_dimensions.group(heading_row + 1, sheet.max_row, outline_level=1, hidden=True)
            sheet.row_dimensions[heading_row].collapsed = True
    output = BytesIO()
    workbook.save(output)
    return f'Control-Zeta-{start[:7]}.xlsx', output.getvalue()


def append_issue(sheet, case, movement):
    sheet.append([case['status'], case['source'], date.fromisoformat(case['date']) if case['date'] else None,
                  case['name'], case['account'], amount(case['amount']), case['currency'],
                  movement.get('reference'), date.fromisoformat(movement['date']) if movement.get('date') else None,
                  movement.get('name'), amount(movement.get('amount')), movement.get('currency'), case['detail']])
    cells = sheet[sheet.max_row]
    for cell in cells:
        # Los textos de las planillas se escriben como texto, incluso si empiezan con "=".
        if isinstance(cell.value, str):
            cell.data_type = 's'
    for index in (2, 8):
        cells[index].number_format = 'dd/mm/yyyy'
    for index in (5, 10):
        cells[index].number_format = '#,##0.00;[Red]-#,##0.00'
    for index in (1, 3, 7, 9, 12):
        cells[index].alignment = Alignment(wrap_text=True, vertical='top')
    line_count = max(len(wrap(str(cells[index].value or ''), width=width))
                     for index, width in ((1, 28), (3, 31), (7, 26), (9, 30), (12, 58)))
    sheet.row_dimensions[sheet.max_row].height = max(18, 14 * line_count + 5)
