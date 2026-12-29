"""Conciliación de Caja y bancos. Solo consulta y exportación en Zeta."""
import base64
from collections import Counter
import csv
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
import json
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import load_workbook
from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

from cash_execution import (
    BANK_LIST, CASH_LIST, HOST, LINKED_DEBIT, RECEIPTS, ZETA_TIMEOUT_MS, ReviewRequired,
    check_distribution, debit_rows, execution_events, filtered_rows, local_amount, open_payment_details,
    path, receipt_list,
)
from cash_movements import folded, review_movements
from chrome_connection import choose_page, connect_chrome
from conciliar import amount, currency, excel_date, normal, number
from process_locks import process_lock
from search_scope import SEARCH_START
from zeta_compras import read_payment_rows
from zeta_export import apply_export_filters, download_excel, validate_export
from zeta_session import PURCHASES, prepare_session


EXPORTS = {
    'receipt': (RECEIPTS, 'Recibos', 'PROVEEDOR'),
    'cash': (CASH_LIST, 'Caja', 'CONCEPTO'),
    'bank': (BANK_LIST, 'Banco', normal('Nº Cuenta')),
}


class StaleExport(ValueError):
    pass


def export_period(filename):
    workbook = load_workbook(filename, read_only=True, data_only=True)
    try:
        period = None
        for cells in workbook.active.iter_rows(max_row=15, values_only=True):
            label = normal(cells[0])
            if label == 'FECHA':
                break
            if label in {'FILTER', 'FILTRO'} and any(str(value or '').strip() for value in cells[1:]):
                filters = ', '.join(str(value).strip().rstrip('.') for value in cells[1:] if value)
                raise StaleExport(f'Zeta mantuvo un filtro de búsqueda: {filters}.')
            if len(cells) >= 3 and normal(cells[1]) == 'AL':
                start, end = excel_date(cells[0]), excel_date(cells[2])
                if start and end and start <= end:
                    period = (start, end)
        if period is None:
            raise StaleExport('El Excel de Zeta no confirma las fechas del reporte.')
        return period
    finally:
        workbook.close()


def download_cash_report(page, directory, start, end, cancelled=lambda: False):
    """Confirmar los filtros en el servidor y cotejar las fechas impresas en el archivo."""
    expected = (start.isoformat(), end.isoformat())
    listing = path(page)
    for attempt in range(2):
        if cancelled():
            raise InterruptedError('Descarga cancelada.')
        apply_export_filters(page, start.strftime('%d/%m/%y'), end.strftime('%d/%m/%y'))
        with page.expect_response(lambda response: urlsplit(response.url).path == listing
                                  and response.request.method == 'POST', timeout=60_000) as refresh:
            page.evaluate("gx.O.executeServerEvent('REFRESH', true, null, false, false)")
        response = refresh.value
        response.finished()
        if not response.ok:
            raise ValueError('Zeta no pudo actualizar los filtros del reporte.')
        page.wait_for_function("""() => !gx.spa.isNavigating() &&
            (typeof gx.evt.processing !== 'boolean' || !gx.evt.processing)""", timeout=20_000)
        filename = download_excel(page, directory, cancelled, timeout=90)
        try:
            if export_period(filename) != expected:
                raise StaleExport(f'Zeta no exportó el período completo del {start:%d/%m/%Y} al {end:%d/%m/%Y}.')
            return filename
        except StaleExport:
            if attempt:
                raise


def read_export(filename, identity, start, end):
    required = {'FECHA', 'COMPROBANTE', 'MONEDA', 'TOTAL', identity}
    workbook = load_workbook(filename, read_only=True, data_only=True)
    try:
        rows = iter(workbook.active.values)
        for index, cells in enumerate(rows, 1):
            headers = {normal(cell): col for col, cell in enumerate(cells)}
            if required <= headers.keys():
                break
            if index >= 15:
                raise ValueError('Encabezado de Zeta no reconocido.')
        else:
            raise ValueError('Encabezado de Zeta no reconocido.')
        result = []
        for row_number, cells in enumerate(rows, index + 1):
            if not any(cell not in (None, '') for cell in cells):
                continue
            row = {key: cells[headers[key]] for key in required}
            day, total = excel_date(row['FECHA']), amount(row['TOTAL'])
            if not day or total is None or not row['COMPROBANTE'] or not row['MONEDA']:
                raise ValueError('El Excel de Zeta tiene una fila sin fecha, moneda, importe o comprobante.')
            if not start <= day <= end:
                raise ValueError('La exportación de Zeta contiene fechas fuera del período solicitado.')
            result.append(dict(date=day, amount=total, currency=currency(row['MONEDA']),
                               kind=folded(row['COMPROBANTE']), identity=folded(row[identity]),
                               number=number(cells[headers[normal('Nº')]]) if normal('Nº') in headers else '',
                               description=folded(cells[headers['DESCRIPCION']]) if 'DESCRIPCION' in headers else '',
                               row=row_number))
        return result
    finally:
        workbook.close()


def result(status, detail, *ids):
    return dict(status=status, detail=detail, documents=list(ids))


def exported(rows, plan, kind, identity, total=None):
    expected = Decimal(plan['amount']) if total is None else total
    return any(row['date'] == plan['date'] and row['kind'] == folded(kind) and
               row['currency'] == plan['currency'] and row['amount'] == expected and
               row['identity'] == folded(identity) for row in rows)


def compare_rows(plan, candidates, account_column, expected_account):
    day = date.fromisoformat(plan['date']).strftime('%d/%m/%y')
    symbol = '$' if plan['currency'] == 'UYU' else 'U$S'
    total = Decimal(plan['amount'])
    exact = [row for row in candidates if row['DOCFECHA1'] == day and
             folded(row[account_column]) == folded(expected_account) and
             row['MNDSIMDOC'] == symbol and local_amount(row['DOCTOTAL']) == total]
    if len(exact) > 1:
        return exact, result('Posible duplicado', 'Varios comprobantes coinciden con el movimiento.',
                             *(row['DOCID'] for row in exact))
    if exact:
        return exact, None
    if len(candidates) == 1:
        row = candidates[0]
        changes = []
        for label, actual, expected in [
            ('fecha', row['DOCFECHA1'], day), ('moneda', row['MNDSIMDOC'], symbol),
            ('importe', local_amount(row['DOCTOTAL']), total),
            ('cuenta', row[account_column], expected_account),
        ]:
            equal = folded(actual) == folded(expected) if label == 'cuenta' else actual == expected
            if not equal:
                changes.append(f'{label} en Zeta {actual} (esperado {expected})')
        return [], result('Revisar', 'Coincidencia cercana · ' + ' · '.join(changes), row['DOCID'])
    if candidates:
        return [], result('Revisar', 'Hay varios comprobantes parecidos.',
                          *(row['DOCID'] for row in candidates))
    return [], result('Faltante', 'No se encontró un comprobante para la fecha y el movimiento.')


def audit_receipt(page, plan, exports, history):
    day = date.fromisoformat(plan['date']).strftime('%d/%m/%y')
    name = plan['name']

    def find():
        rows = receipt_list(page, day, name)
        return [dict(row, MNDSIMDOC={'1': '$', '2': 'U$S'}.get(row['MNDIDDOC'], row['MNDIDDOC']))
                for row in rows if row['CMPIDDOC'] == '25' and row['PRVIDDOC'] == plan['supplier']]

    candidates = find()
    exact, problem = compare_rows(plan, candidates, 'CAJANOMDOC', 'Caja Principal')
    if problem:
        known = [row for row in candidates if row['DOCID'] == history.get('receipt_id')]
        if problem['status'] == 'Revisar' and known:
            _, problem = compare_rows(plan, known, 'CAJANOMDOC', 'Caja Principal')
            problem['status'] = 'Mal cargado'
        if problem['status'] == 'Faltante' and exported(exports['receipt'], plan, 'Recibo de Pago', name):
            return result('Revisar', 'El Excel contiene un recibo coincidente y la lista no permitió identificarlo.')
        return problem
    receipt_id = exact[0]['DOCID']
    known_id = history.get('receipt_id')
    if known_id and known_id != receipt_id:
        return result('Revisar', 'Coincide otro recibo. El número guardado por Cerecito es distinto.',
                      known_id, receipt_id)
    if not exported(exports['receipt'], plan, 'Recibo de Pago', name):
        return result('Revisar', 'El recibo figura en Zeta y falta en el Excel exportado.', receipt_id)
    try:
        open_payment_details(page, receipt_id, find)
        page.locator('#GridContainerTbl').wait_for(state='attached')
        page.locator(LINKED_DEBIT).first.or_(
            page.get_by_text('No se encontraron registros', exact=True).first
        ).first.wait_for(state='attached')
        links = debit_rows(page)
        bank = plan['account'] != 'Caja Principal'
        if bank and not links:
            return result('Mal cargado', 'El recibo está guardado, pero falta vincular el débito bancario.', receipt_id)
        if len(links) > 1:
            return result('Posible duplicado', 'El recibo tiene varios comprobantes vinculados.',
                          receipt_id, *(row['DOCIDFP2'] for row in links))
        if not bank and links:
            return result('Mal cargado', 'El recibo en efectivo tiene un débito vinculado.',
                          receipt_id, links[0]['DOCIDFP2'])
        ids = [receipt_id]
        if bank:
            link = links[0]
            ids.append(link['DOCIDFP2'])
            received = dict(date=link['vFECHA'], account=link['vBANCO'].split(' - ', 1)[0],
                            currency={'1': 'UYU', '2': 'USD'}.get(link['vMNDIDDOC'], link['vMNDIDDOC']),
                            amount=local_amount(link['vDOCTOTAL']))
            expected = dict(date=day, account=plan['account'], currency=plan['currency'],
                            amount=Decimal(plan['amount']))
            labels = dict(date='fecha', account='cuenta', currency='moneda', amount='importe')
            differences = [f'{labels[key]} {received[key]} (esperado {value})'
                           for key, value in expected.items() if received[key] != value]
            if link['DOCIDFP1'] != receipt_id or link['VINFPTIPO'] != '52':
                differences.append('el vínculo no identifica un débito bancario de este recibo')
            if differences:
                return result('Mal cargado', 'Débito vinculado · ' + ' · '.join(differences), *ids)
        try:
            check_distribution(page, plan, receipt_id, bank=bank)
        except ReviewRequired:
            expected_method = 'Egreso Bancario' if bank else 'Efectivo'
            methods = [f'{row["name"]} por {row["amount"]}' for row in read_payment_rows(page)
                       if local_amount(row['amount'])]
            current = ', '.join(methods) or 'sin importe distribuido'
            return result('Mal cargado', f'Forma de pago en Zeta: {current}. '
                          f'Se esperaba {expected_method} por {plan["amount"]}.', *ids)
        if bank and not exported(exports['bank'], plan, 'Egreso Bancario', plan['account']):
            return result('Revisar', 'El débito está vinculado y falta en el Excel bancario.', *ids)
        return result('Bien', 'Recibo, forma de pago y débito verificados.' if bank else
                      'Recibo y pago en efectivo verificados.', *ids)
    except (PlaywrightTimeout, ReviewRequired):
        return result('Revisar', 'No se pudo confirmar el vínculo y la forma de pago en Zeta.', receipt_id)


def audit_expense(page, plan, exports, history):
    day = date.fromisoformat(plan['date']).strftime('%d/%m/%y')
    op = plan['operation']
    bank = op == 'bank'
    listing, label, _ = EXPORTS[op]
    account_column = 'CUENTANRO' if bank else 'CAJANOMDOC'
    doc_type = '52' if bank else '42'
    document_kind = 'Egreso Bancario' if bank else 'Egreso de Caja'
    columns = ['DOCID', 'DOCFECHA1', 'CMPIDDOC', account_column, 'MNDSIMDOC',
               'DOCTOTAL', 'CONCEPTONOMDOC', 'DOCCONCEPTO']
    rows = filtered_rows(page, listing, day, plan['description'], columns)
    candidates = [row for row in rows if row['CMPIDDOC'] == doc_type and
                  (folded(row['DOCCONCEPTO']) == folded(plan['description']) or
                   row['DOCID'] == history.get('document_id'))]
    identity = plan['account'] if bank else plan['concept_name']
    if plan.get('grouped_fee'):
        symbol = '$' if plan['currency'] == 'UYU' else 'U$S'
        candidates = [row for row in candidates if row['MNDSIMDOC'] == symbol and
                      folded(row[account_column]) == folded(plan['account'])]
        ids = [row['DOCID'] for row in candidates]
        if candidates:
            actual = sum(local_amount(row['DOCTOTAL']) for row in candidates)
            if actual == Decimal(plan['amount']) and all(
                folded(row['CONCEPTONOMDOC']) == folded(plan['concept_name']) and
                exported(exports[op], plan, document_kind, identity, local_amount(row['DOCTOTAL']))
                for row in candidates
            ):
                return result('Bien', 'Total de comisiones verificado.', *ids)
            return result('Revisar', f'Comisiones en Zeta por {actual} (esperado {plan["amount"]}). '
                          'Revisá el total, el concepto y el Excel bancario.', *ids)
    exact, problem = compare_rows(plan, candidates, account_column, plan['account'])
    if problem:
        if problem['status'] == 'Faltante' and exported(exports[op], plan, document_kind, identity):
            return result('Revisar', f'Hay un importe coincidente en el Excel de {label}. Falta identificar el egreso.')
        if problem['status'] == 'Revisar' and problem['documents'] == [history.get('document_id')]:
            problem['status'] = 'Mal cargado'
        return problem
    row = exact[0]
    doc_id = row['DOCID']
    known_id = history.get('document_id')
    if known_id and known_id != doc_id:
        return result('Revisar', 'Coincide otro egreso. El número guardado por Cerecito es distinto.',
                      known_id, doc_id)
    if folded(row['DOCCONCEPTO']) != folded(plan['description']) or (
        folded(row['CONCEPTONOMDOC']) != folded(plan['concept_name'])
    ):
        return result('Mal cargado', f'En Zeta figura {row["CONCEPTONOMDOC"]} · {row["DOCCONCEPTO"]}. '
                      f'Se esperaba {plan["concept_name"]} · {plan["description"]}.', doc_id)
    if not exported(exports[op], plan, document_kind, identity):
        return result('Revisar', f'El egreso figura en Zeta y falta en el Excel de {label}.', doc_id)
    return result('Bien', 'Egreso verificado.', doc_id)


def write_report(bundle, results):
    report = StringIO(newline='')
    writer = csv.writer(report, delimiter=';')
    writer.writerow(['Estado', 'Fecha', 'Origen', 'Proveedor o concepto', 'Cuenta',
                     'Importe', 'Moneda', 'Comprobantes Zeta', 'Detalle'])
    for row in results:
        values = [row[key] for key in ('status', 'date', 'source', 'name', 'account', 'amount', 'currency')]
        values += [', '.join(row['documents']), row['detail']]
        writer.writerow(["'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value
                         for value in values])
    bundle.writestr('Detalle de conciliación.csv', report.getvalue().encode('utf-8-sig'))


def open_export_listing(page, listing, label, config, company):
    if not page.url.startswith(HOST + '/') or path(page) != listing:
        page.goto(HOST + listing, wait_until='domcontentloaded')
    if path(page) in {'/z.info.inicio', '/z.usuarios.seleccionarempresa', '/z.usuarios.home'}:
        prepare_session(page, dict(config, empresa_rut=company), reuse_current=True)
        if path(page) != listing:
            page.goto(HOST + listing, wait_until='domcontentloaded')
    if not page.url.startswith(HOST + '/') or path(page) != listing:
        raise ValueError(f'Zeta no abrió el listado de {label}.')
    rut = re.search(r'RUT:\s*' + re.escape(company) + r'\b', page.locator('body').inner_text())
    if listing == PURCHASES:
        rut_field = page.locator('#vEMPRUT')
        if rut_field.count() == 1:
            rut = re.sub(r'\D', '', rut_field.input_value()) == company
    if not rut:
        raise ValueError(f'El listado de {label} no corresponde a la empresa de Cerecito.')


def download_monthly_exports(store, cancelled=lambda: False):
    today = date.today()
    start = today.replace(day=1)
    end = today
    company = store.company()
    config = json.loads((store.directory / 'configuracion_zeta.json').read_text(encoding='utf-8-sig'))
    archive = BytesIO()
    with process_lock(store.directory / 'estado/bot.lock'):
        store.assert_idle()
        with TemporaryDirectory(dir=store.directory / 'salida') as temp, \
                ZipFile(archive, 'w', ZIP_DEFLATED) as bundle, sync_playwright() as pw:
            endpoint = config.get('chrome', {}).get('endpoint') or 'http://127.0.0.1:9223'
            page = choose_page(connect_chrome(pw, config, endpoint=endpoint), config)
            page.set_default_timeout(ZETA_TIMEOUT_MS)
            reports = [*EXPORTS.values(), (PURCHASES, 'Compras', None)]
            for listing, label, identity in reports:
                try:
                    open_export_listing(page, listing, label, config, company)
                    filename = download_cash_report(page, temp, start, end, cancelled)
                    if identity is None:
                        validate_export(filename, start=start.isoformat(), end=end.isoformat())
                    else:
                        read_export(filename, identity, start.isoformat(), end.isoformat())
                    bundle.write(filename, f'{label}-{start:%Y-%m}.xlsx')
                except Exception as error:
                    raise ValueError(f'Exportación de {label}. {str(error).splitlines()[0]}') from error
    return f'Zeta-{start:%Y-%m}.zip', archive.getvalue()


def audit_cash(store):
    company = store.company()
    config = json.loads((store.directory / 'configuracion_zeta.json').read_text(encoding='utf-8-sig'))
    with process_lock(store.directory / 'estado/bot.lock'):
        store.assert_idle()
        review = review_movements(store)
        plans = []
        for item in review['movements']:
            plan = item['review'].get('plan')
            if plan and not item['review'].get('skipped'):
                plans.append(dict(plan, id=item['id'], date=item['date'],
                                  source=f'{item["sheet"]} · fila {item["row"]}', name=item['concept']))
        if not plans:
            raise ValueError('Aprobá los movimientos que querés conciliar en Caja y bancos.')
        catalog = {(r['kind'], r['code']): r['name'] for r in store.catalog()}
        for plan in plans:
            plan['name'] = catalog.get(('supplier', plan['supplier']), plan['name'])
            plan['concept_name'] = catalog.get(('concept', plan['concept_code']), '')
        history = {}
        for event in execution_events(store, company):
            if event['action'] == 'retry_deleted_receipt':
                history.pop(event['movement_id'], None)
            elif event['action'] != 'preflight_review':
                history.setdefault(event['movement_id'], {}).update(event['details'])
        today = date.today()
        dates = [date.fromisoformat(p['date']) for p in plans if SEARCH_START.isoformat() <= p['date'] <= today.isoformat()]
        if not dates:
            raise ValueError('No hay movimientos aprobados dentro del período consultable en Zeta.')
        start, end = min(dates), max(dates)
        archive = BytesIO()
        results = []
        with TemporaryDirectory(dir=store.directory / 'salida') as temp, ZipFile(archive, 'w', ZIP_DEFLATED) as bundle, sync_playwright() as pw:
            endpoint = config.get('chrome', {}).get('endpoint') or 'http://127.0.0.1:9223'
            browser = connect_chrome(pw, config, endpoint=endpoint)
            page = choose_page(browser, config)
            page.set_default_timeout(ZETA_TIMEOUT_MS)
            exports = {op: [] for op in EXPORTS}
            cursor = start
            while cursor <= end:
                last = min(cursor + timedelta(days=364), end)
                for op, (listing, label, identity) in EXPORTS.items():
                    try:
                        open_export_listing(page, listing, label, config, company)
                        filename = download_cash_report(page, temp, cursor, last)
                        exports[op].extend(read_export(filename, identity, cursor.isoformat(), last.isoformat()))
                        bundle.write(filename, f'{label}-{cursor}-a-{last}.xlsx')
                    except Exception as error:
                        raise ValueError(f'Exportación de {label}. {str(error).splitlines()[0]}') from error
                cursor = last + timedelta(days=1)
            for plan in sorted(plans, key=lambda p: (p['date'], p['source']), reverse=True):
                if not start.isoformat() <= plan['date'] <= end.isoformat():
                    outcome = result('Revisar', 'La fecha queda fuera del período consultable en Zeta.')
                else:
                    verify = audit_receipt if plan['operation'] == 'receipt' else audit_expense
                    try:
                        outcome = verify(page, plan, exports, history.get(plan['id'], {}))
                    except (ReviewRequired, PlaywrightTimeout, ValueError) as error:
                        outcome = result('Revisar', str(error).splitlines()[0])
                results.append(dict(outcome, **{key: plan[key] for key in (
                    'date', 'source', 'name', 'account', 'amount', 'currency'
                )}))
            assigned = Counter(doc for row in results if row['status'] == 'Bien' for doc in row['documents'])
            for row in results:
                if row['status'] == 'Bien' and any(assigned[doc] > 1 for doc in row['documents']):
                    row.update(status='Posible duplicado',
                               detail='El mismo comprobante coincide con más de un movimiento de la planilla.')
            write_report(bundle, results)
        return dict(rows=results, start=start.isoformat(), end=end.isoformat(),
                    archive=base64.b64encode(archive.getvalue()).decode('ascii'))
