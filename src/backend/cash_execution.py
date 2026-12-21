"""Ejecución de recibos aprobados en la sesión abierta de Zeta."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import re
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

from cash_movements import bank_fee_concept, folded, review_movements, save_bank_fee_plan
from chrome_connection import choose_page, connect_chrome
from process_locks import process_lock
from zeta_compras import administration_cashbox


HOST = 'https://www.zetasoftware.com'
PREFIX = '/z.gestion.comprobantes.'
RECEIPTS = PREFIX + 'recibospagosww'
RECEIPT = PREFIX + 'recibospagos'
PAYMENTS = PREFIX + 'egresoscajafp'
EDIT_PAYMENT = PREFIX + 'egresocajafp'
DEBIT = PREFIX + 'debitosbancarios'
CASH_LIST = PREFIX + 'movimientoscaja'
BANK_LIST = PREFIX + 'movimientosbancarios'
CASH_EXPENSE = PREFIX + 'egresoscaja'
ADMINISTRATION_CASHBOX = 'Caja Administración'
PRINCIPAL_CASHBOX = 'Caja Principal'
PAYMENT_EDIT_DELAY_MS = 400
LINKED_DEBIT = '[id^="span_"][id*="DOCIDFP2_"]'
PROMPT_TIMEOUT_MS = 8000
PAYMENT_NAVIGATION_TIMEOUT_MS = 12000
ZETA_TIMEOUT_MS = 20000


class ReviewRequired(ValueError):
    pass


def local_amount(value):
    return Decimal(str(value).strip().replace('.', '').replace(',', '.'))


def path(page):
    return urlsplit(page.url).path


def wait_path(page, expected, timeout=None):
    page.wait_for_url(lambda url: urlsplit(url).path == expected, wait_until='domcontentloaded',
                      timeout=timeout)


def field(page, selector, value):
    control = page.locator(selector)
    control.fill(value)
    control.press('Tab')


def select_from_prompt(page, selector, prompt_name, query, choice):
    page.locator(selector + ' + span a').click()
    iframe = 'iframe[src*="' + prompt_name + '"]'
    prompt = page.frame_locator(iframe)
    prompt.locator('#GridContainerTbl').wait_for(state='attached')
    for attempt in range(2):
        field(prompt, '#vFILTERFULLTEXT', query)
        try:
            choice(prompt).click(timeout=PROMPT_TIMEOUT_MS)
            break
        except PlaywrightTimeout:
            if attempt:
                raise ReviewRequired('Zeta no devolvió una opción única para «' + query + '».')
            field(prompt, '#vFILTERFULLTEXT', '')
    page.locator(iframe).wait_for(state='hidden')


def filter_field(page, selector, value):
    if page.locator(selector).input_value() == value:
        return
    current_path = path(page)
    with page.expect_response(lambda r: urlsplit(r.url).path == current_path and r.request.method == 'POST'):
        field(page, selector, value)
    page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')


def receipt_list(page, day, name, end_day=None):
    return filtered_rows(page, RECEIPTS, day, name, [
        'DOCID', 'DOCFECHA1', 'PRVIDDOC', 'PRVNOMDOC', 'CMPIDDOC', 'CAJANOMDOC',
        'DOCCONCEPTO', 'MNDIDDOC', 'DOCTOTAL', 'DOCSALDO',
    ], end_day=end_day)


def filtered_rows(page, destination, day, query, columns, *, end_day=None):
    if path(page) != destination:
        page.goto(HOST + destination, wait_until='domcontentloaded')
    end_day = end_day or day
    end_selector = '#vDOCFECHA1_TO'
    previous_end = page.locator(end_selector).input_value()
    try:
        moving_past_end = datetime.strptime(day, '%d/%m/%y') > datetime.strptime(previous_end, '%d/%m/%y')
    except ValueError:
        moving_past_end = False
    if moving_past_end:
        filter_field(page, end_selector, end_day)
    filter_field(page, '#vDOCFECHA1', day)
    filter_field(page, end_selector, end_day)
    filter_field(page, '#vFILTERFULLTEXT', query)
    text = page.locator('body').inner_text()
    if re.search(r'Página\s+\d+\s+de\s+(?:[2-9]|\d{2,})\b', text):
        raise ReviewRequired('La búsqueda exacta devuelve varias páginas. Revisá el movimiento en Zeta.')
    return page.locator('[id^="span_DOCID_"]').evaluate_all("""(elements, columns) => elements.map(element => {
        const row = element.closest('tr');
        return Object.fromEntries(columns.map(key => [key,
            row.querySelector('[id^="span_'+key+'_"]')?.textContent.trim() || '']));
    })""", columns)


def open_payment_details(page, receipt_id, restore_list):
    # El identificador es texto del propio span, que puede estar en una columna oculta.
    cell = page.locator('[id^="span_DOCID_"]').filter(has_text=re.compile('^' + re.escape(receipt_id) + '$'))
    row = cell.locator('xpath=ancestor::tr[1]')
    menu = row.locator('button[data-id^="vACCIONES_"]')
    for attempt in range(2):
        try:
            menu.wait_for(state='visible', timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
            page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()',
                                   timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
            if path(page) == PAYMENTS:
                return
            row.locator('select[id^="vACCIONES_"]').select_option('6', force=True, timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
            wait_path(page, PAYMENTS, timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
            return
        except PlaywrightTimeout:
            if path(page) == PAYMENTS:
                return
            if attempt or path(page) != RECEIPTS:
                raise ReviewRequired('El recibo ' + receipt_id +
                                     ' está guardado, pero Zeta no abrió Formas de Pago.') from None
            page.reload(wait_until='domcontentloaded')
            restore_list()


def add_receipt(page, day, plan, name, checkpoint):
    page.locator('#BTNINSERT').click()
    wait_path(page, RECEIPT)
    field(page, '#DOCFECHA1', day)
    page.locator('#MNDIDDOC').select_option('1' if plan['currency'] == 'UYU' else '2')
    page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
    supplier = page.locator('#PRVIDDOC')
    select_from_prompt(page, '#PRVIDDOC', 'contactosproveedorprompt', name, lambda prompt:
                       prompt.get_by_text(plan['supplier'], exact=True).locator('xpath=ancestor::tr[1]')
                       .locator('[title="Seleccionar"]'))
    expected_supplier = plan['supplier'] + ' - ' + name
    page.wait_for_function("""expected => {
        const input = document.querySelector('#PRVIDDOC');
        return input?.value.trim().toLowerCase() === expected.toLowerCase();
    }""", arg=expected_supplier)
    field(page, '#DOCTOTAL', plan['amount'].replace('.', ','))
    page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
    cashbox = page.locator('#CAJAIDDOC')
    expected_cashbox = plan['cashbox']
    if expected_cashbox == ADMINISTRATION_CASHBOX:
        cashbox.select_option(value=administration_cashbox(page))
        page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
    if (page.locator('#DOCFECHA1').input_value() != day or
            not supplier.input_value().startswith(plan['supplier'] + ' - ') or
            page.locator('#MNDIDDOC').input_value() != ('1' if plan['currency'] == 'UYU' else '2') or
            (cashbox.input_value() != administration_cashbox(page) if expected_cashbox == ADMINISTRATION_CASHBOX
             else folded(cashbox.locator('option:checked').inner_text()) != folded(expected_cashbox)) or
            local_amount(page.locator('#DOCTOTAL').input_value()) != Decimal(plan['amount'])):
        raise ReviewRequired('Zeta cambió los datos del alta. Revisá el formulario.')
    checkpoint('receipt_intent')
    page.locator('#BTNTRN_ENTER').click()
    wait_path(page, RECEIPTS)


def debit_rows(page):
    return page.locator(LINKED_DEBIT).evaluate_all("""elements => elements.map(element => {
        const row = element.closest('tr');
        const prefix = element.id.split('DOCIDFP2_')[0];
        const columns = ['DOCIDFP1','DOCIDFP2','VINFPTIPO','vFECHA','vBANCO','vDOCTOTAL','vMNDIDDOC'];
        return Object.fromEntries(columns.map(key => [key,
            row.querySelector('[id^="'+prefix+key+'_"]')?.textContent.trim() || '']));
    })""")


def check_distribution(page, plan, receipt_id, *, bank):
    from zeta_compras import read_payment_rows
    rows = [r for r in read_payment_rows(page) if local_amount(r['amount']) != 0]
    name = 'Egreso Bancario' if bank else 'Efectivo'
    if (len(rows) != 1 or rows[0]['docid'] != receipt_id or rows[0]['name'] != name or
            local_amount(rows[0]['amount']) != Decimal(plan['amount']) or
            rows[0]['currency'] != ('1' if plan['currency'] == 'UYU' else '2')):
        raise ReviewRequired('La distribución de medios de pago requiere revisión.')


def finish_payment(page, plan, day, receipt_id, checkpoint, last, reopen=None):
    bank = plan['account'] != 'Caja Principal'
    total = Decimal(plan['amount'])
    page.locator('#GridContainerTbl').wait_for(state='attached')
    linked_row = page.locator(LINKED_DEBIT).first
    if last in {'debit_saved', 'debit_intent'}:
        try:
            linked_row.wait_for(state='attached', timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
        except PlaywrightTimeout:
            if path(page) == PAYMENTS:
                page.reload(wait_until='domcontentloaded')
            elif reopen is not None:
                reopen()
            try:
                linked_row.wait_for(state='attached', timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
            except PlaywrightTimeout:
                raise ReviewRequired('El recibo ' + receipt_id +
                                     ' sigue sin mostrar el débito después de recargar. Revisá el movimiento bancario antes de repetirlo.') from None
    else:
        linked_row.or_(page.get_by_text('No se encontraron registros', exact=True).first).first.wait_for(state='attached')
    if not bank:
        check_distribution(page, plan, receipt_id, bank=False)
        if debit_rows(page):
            raise ReviewRequired('El recibo en efectivo tiene un débito vinculado.')
        return None

    def verify_debit(rows):
        currency = '1' if plan['currency'] == 'UYU' else '2'
        if len(rows) != 1:
            raise ReviewRequired('La distribución tiene más de un documento vinculado o falta el débito.')
        row = rows[0]
        if (row['DOCIDFP1'] != receipt_id or row['VINFPTIPO'] != '52' or
                row['vFECHA'] != day or not row['vBANCO'].startswith(plan['account'] + ' - ') or
                row['vMNDIDDOC'] != currency or local_amount(row['vDOCTOTAL']) != total):
            raise ReviewRequired('El débito vinculado no coincide con el recibo, cuenta, fecha, moneda o importe.')
        return row['DOCIDFP2']

    linked = debit_rows(page)
    if not linked:
        if last in {'debit_intent', 'debit_saved'}:
            raise ReviewRequired('El guardado del débito quedó sin confirmar. Revisá si existe antes de reintentar.')
        check_distribution(page, plan, receipt_id, bank=False)
        add = page.locator('#vAGREGAR')
        add.focus()
        add.press('Home')
        add.press('End')
        add.press('Tab')
        wait_path(page, DEBIT)
        account = page.locator('#CUENTAID')
        labels = account.locator('option').all_text_contents()
        matches = [label.strip() for label in labels if label.strip().startswith(plan['account'] + ' - ')]
        if len(matches) != 1:
            raise ReviewRequired('La cuenta bancaria no está identificada de forma única.')
        account.select_option(label=matches[0])
        if (page.locator('#DOCFECHA1').input_value() != day or
                local_amount(page.locator('#DOCTOTAL').input_value()) != total):
            raise ReviewRequired('El débito de Zeta tiene una fecha o importe distinto.')
        checkpoint('debit_intent')
        page.locator('#BTNTRN_ENTER').click()
        wait_path(page, PAYMENTS)
        linked_row.wait_for(state='attached')
        linked = debit_rows(page)
    debit_id = verify_debit(linked)
    if last != 'debit_saved':
        checkpoint('debit_saved', receipt_id=receipt_id, debit_id=debit_id)
    try:
        check_distribution(page, plan, receipt_id, bank=True)
    except ReviewRequired:
        check_distribution(page, plan, receipt_id, bank=False)
        editor = page.locator('#BTNENTER[value="Editar"]')
        for attempt in range(2):
            try:
                if path(page) != EDIT_PAYMENT:
                    editor.wait_for(state='visible', timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
                    page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()',
                                           timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
                    page.wait_for_timeout(PAYMENT_EDIT_DELAY_MS)
                    editor.click(timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
                    wait_path(page, EDIT_PAYMENT, timeout=PAYMENT_NAVIGATION_TIMEOUT_MS)
                page.locator('#FPIMPORTE_0001').wait_for()
                break
            except PlaywrightTimeout:
                if attempt:
                    raise ReviewRequired('Zeta no abrió el editor del recibo ' + receipt_id +
                                         ' después de recuperar la pantalla.') from None
                if path(page) in {PAYMENTS, EDIT_PAYMENT}:
                    page.reload(wait_until='domcontentloaded')
                elif reopen is not None:
                    reopen()
                else:
                    raise ReviewRequired('Zeta salió de Formas de Pago antes de abrir Editar.') from None
                if path(page) == PAYMENTS:
                    page.locator('#GridContainerTbl').wait_for(state='attached')
                    linked_row.wait_for(state='attached')
                    verify_debit(debit_rows(page))
                    check_distribution(page, plan, receipt_id, bank=False)
        inputs = page.locator('[id^="FPIMPORTE_"]').all()
        if not inputs or local_amount(inputs[0].input_value()) != total or any(
                local_amount(control.input_value()) for control in inputs[1:]):
            raise ReviewRequired('Hay una distribución dividida que requiere revisión manual.')
        page.locator('#FORMAPAGOID_0001').select_option(label='Egreso Bancario')
        page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
        page.wait_for_timeout(PAYMENT_EDIT_DELAY_MS)
        try:
            page.locator('#BTNTRN_ENTER').click()
            wait_path(page, PAYMENTS)
        except PlaywrightTimeout:
            if path(page) == PAYMENTS:
                page.reload(wait_until='domcontentloaded')
            else:
                if reopen is None:
                    raise ReviewRequired('Guardado de la distribución pendiente de verificar.') from None
                reopen()
    if path(page) != PAYMENTS:
        raise ReviewRequired('Zeta no volvió al detalle de las formas de pago.')
    page.locator('#GridContainerTbl').wait_for(state='attached')
    check_distribution(page, plan, receipt_id, bank=True)
    linked_row.wait_for(state='attached')
    return verify_debit(debit_rows(page))


def execution_events(store, company):
    with store.connect() as db:
        return [dict(row, details=json.loads(row['details'])) for row in db.execute(
            "SELECT movement_id,action,details,recorded FROM cash_events WHERE company=? "
            "AND action IN ('receipt_intent','receipt_saved','debit_intent','debit_saved','movement_intent','verified','recorded_review','execution_error','preflight_review','retry_deleted_receipt') "
            "ORDER BY rowid", (company,))]


def execute_approved(store, movement_ids, fee_ids=(), workbook_id=None):
    from cash_preflight import check_batch, fee_key
    company = store.company()
    config = json.loads((store.directory / 'configuracion_zeta.json').read_text(encoding='utf-8-sig'))
    with process_lock(store.directory / 'estado/bot.lock'):
        store.assert_idle()
        events = execution_events(store, company)
        histories = defaultdict(list)
        for event in events:
            if event['action'] == 'retry_deleted_receipt':
                histories[event['movement_id']].clear()
            elif event['action'] not in {'execution_error', 'preflight_review'}:
                histories[event['movement_id']].append(event)
        owned_receipts = {key for key, history in histories.items()
                          if any(event['details'].get('receipt_id') for event in history)}
        verified = {event['movement_id'] for event in events if event['action'] in {'verified', 'recorded_review'}}
        requested = set(movement_ids)
        requested_fees = set(fee_ids)
        review = review_movements(store)
        if workbook_id is not None and workbook_id != review['workbook_id']:
            raise ValueError('Cambió el Excel importado. Actualizá el plan antes de cargar.')
        covered = set(review['covered_fee_rows'])
        catalog = store.catalog()
        approved, fees_to_prepare = [], []
        for item in review['movements']:
            item_id = item['id']
            if (item_id in verified or item['review'].get('skipped') or item.get('fee_group')
                    or item['colors']):
                continue
            plan = item['review'].get('plan') or {}
            if item['individual_bank_fee'] or plan.get('individual_fee'):
                if item_id in covered:
                    continue
                if plan.get('individual_fee') and (item_id in requested or item_id in requested_fees):
                    approved.append(item)
                elif item_id in requested_fees:
                    fees_to_prepare.append(item)
            elif item_id in requested and plan:
                approved.append(item)
        fee_warning = ''
        if fees_to_prepare:
            try:
                concept_code = bank_fee_concept(catalog)
            except ValueError as error:
                fee_warning = f'{len(fees_to_prepare)} comisiones pendientes. {error}'
            else:
                with store.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    for item in fees_to_prepare:
                        item['review']['plan'] = save_bank_fee_plan(db, company, item, concept_code)
                    approved.extend(fees_to_prepare)
        if not approved:
            raise ValueError(fee_warning or 'No hay pagos ni comisiones pendientes para cargar.')
        suppliers = {r['code']: r['name'] for r in catalog if r['kind'] == 'supplier'}
        concepts = {r['code']: r['name'] for r in catalog if r['kind'] == 'concept'}
        with sync_playwright() as playwright:
            endpoint = config.get('chrome', {}).get('endpoint') or 'http://127.0.0.1:9223'
            browser = connect_chrome(playwright, config, endpoint=endpoint)
            page = choose_page(browser, config)
            page.set_default_timeout(ZETA_TIMEOUT_MS)
            if urlsplit(page.url).hostname != urlsplit(HOST).hostname:
                raise ValueError('Abrí Zeta en el Chrome de Cerecito.')
            checked, blocked = check_batch(page, config, company, store.directory / 'salida',
                                           review['movements'], approved, suppliers, verified | covered, owned_receipts)
            with store.connect() as db:
                for item in approved:
                    if item['id'] not in blocked:
                        continue
                    payload = dict(item['review']['plan'], date=item['date'], sheet=item['sheet'],
                                   row=item['row'], error=blocked[item['id']])
                    db.execute('INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,?,?)',
                               (company, item['id'], 'preflight_review', json.dumps(payload, ensure_ascii=False)))
            requires_review = len(blocked)
            fees_recorded = Counter()
            loaded = 0
            for item, fee_existing in sorted(
                    checked, key=lambda pair: (pair[1] is None, pair[0]['date'], pair[0]['row'])):
                item_id = item['id']
                history = histories[item_id]
                details = dict(item['review']['plan'], date=item['date'], sheet=item['sheet'], row=item['row'])

                # An interrupted operation must be reconciled against the box used at its first save.
                details['cashbox'] = (
                    history[-1]['details'].get('cashbox', PRINCIPAL_CASHBOX) if history else
                    ADMINISTRATION_CASHBOX if details['account'] == PRINCIPAL_CASHBOX else PRINCIPAL_CASHBOX
                )

                def checkpoint(action, **extra):
                    payload = dict(details, **extra)
                    with store.connect() as db:
                        db.execute('INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,?,?)',
                                   (company, item_id, action, json.dumps(payload, ensure_ascii=False)))
                    if action != 'execution_error':
                        record = {'movement_id': item_id, 'action': action, 'details': payload}
                        history.append(record)
                        events.append(record)

                for attempt in range(2):
                    last = history[-1]['action'] if history else None
                    try:
                        if details.get('operation', 'receipt') == 'receipt':
                            receipt_id = next((event['details']['receipt_id'] for event in reversed(history)
                                               if event['details'].get('receipt_id')), None)
                            run_payment(page, details, item_id, suppliers, checkpoint, last, receipt_id)
                        else:
                            assigned_documents = {
                                event['details']['document_id'] for event in events
                                if event['movement_id'] != item_id and event['details'].get('document_id')
                            }
                            if fee_existing is not None:
                                key = fee_key(item)
                                details['fee_existing_limit'] = fee_existing + fees_recorded[key]
                                if history:
                                    details['fee_previous_documents'] = history[-1]['details'].get(
                                        'fee_previous_documents', [])
                            if run_standalone(page, details, item_id, concepts, checkpoint, last, assigned_documents) is False:
                                requires_review += 1
                        if history and history[-1]['action'] in {'verified', 'recorded_review'}:
                            loaded += 1
                            if fee_existing is not None:
                                fees_recorded[fee_key(item)] += 1
                        break
                    except ReviewRequired as error:
                        checkpoint('execution_error', error=str(error))
                        requires_review += 1
                        break
                    except PlaywrightTimeout as error:
                        where = [frame for frame in traceback.extract_tb(error.__traceback__)
                                 if frame.filename == __file__]
                        step = where[-1].line if where else 'Navegación en Zeta'
                        zeta_paths = {RECEIPTS, RECEIPT, PAYMENTS, EDIT_PAYMENT, DEBIT, BANK_LIST, CASH_LIST, CASH_EXPENSE}
                        if (not browser.is_connected() or page.is_closed() or
                                urlsplit(page.url).hostname != urlsplit(HOST).hostname or path(page) not in zeta_paths):
                            checkpoint('execution_error', error='Se perdió la sesión de Zeta.', step=step)
                            return {'error': 'Se perdió la sesión de Zeta. El avance quedó guardado.'}
                        if attempt:
                            checkpoint('execution_error', error='Zeta no respondió a tiempo.', step=step)
                            requires_review += 1
                            break
                        if path(page) in {RECEIPTS, BANK_LIST, CASH_LIST}:
                            try:
                                page.reload(wait_until='domcontentloaded')
                            except PlaywrightTimeout:
                                checkpoint('execution_error', error='Zeta no respondió al recargar.', step=step)
                                return {'error': 'Zeta no respondió al recargar. El avance quedó guardado.'}
                    except Exception as error:
                        message = str(error).splitlines()[0]
                        checkpoint('execution_error', error=message)
                        return {'error': message}
    return {'completed': True, 'requires_review': requires_review, 'fee_warning': fee_warning,
            'loaded': loaded, 'preflight_excluded': len(blocked)}


def run_standalone(page, details, item_id, concepts, checkpoint, last, assigned_documents=()):
    issued = date.fromisoformat(details['date'])
    if not date(2026, 6, 1) <= issued <= date.today():
        raise ReviewRequired('La fecha queda fuera del período de carga.')
    day = issued.strftime('%d/%m/%y')
    bank = details['operation'] == 'bank'
    listing, form, doc_type = (BANK_LIST, DEBIT, '52') if bank else (CASH_LIST, CASH_EXPENSE, '42')
    account_column = 'CUENTANRO' if bank else 'CAJANOMDOC'
    expected_account = details['account'] if bank else details['cashbox']
    currency = '1' if details['currency'] == 'UYU' else '2'
    currency_label = '$' if currency == '1' else 'U$S'
    concept = concepts.get(details.get('concept_code'))
    if not concept:
        raise ReviewRequired('El concepto de egreso ya no figura en el catálogo.')
    details['concept_name'] = concept
    description = details['description']
    amount = Decimal(details['amount'])
    columns = ['DOCID', 'DOCFECHA1', 'CMPIDDOC', account_column, 'MNDSIMDOC',
               'DOCTOTAL', 'DOCREFERENCIA', 'CONCEPTONOMDOC', 'DOCCONCEPTO']

    def find():
        if not details.get('grouped_fee'):
            return filtered_rows(page, listing, day, description, columns)
        start = max(date(2026, 6, 1), issued - timedelta(days=1))
        end = min(date.today(), issued + timedelta(days=1))
        return filtered_rows(page, listing, start.strftime('%d/%m/%y'), description, columns,
                             end_day=end.strftime('%d/%m/%y'))

    rows = find()
    if details.get('grouped_fee'):
        related = [row for row in rows if row['DOCFECHA1'] == day and row['CMPIDDOC'] == doc_type
                   and folded(row[account_column]) == folded(expected_account) and row['MNDSIMDOC'] == currency_label
                   and folded(row['DOCCONCEPTO']) == folded(description)]
        if related and not last:
            if (sum(local_amount(row['DOCTOTAL']) for row in related) == amount and
                    all(folded(row['CONCEPTONOMDOC']) == folded(concept) for row in related)):
                checkpoint('verified', document_id=related[0]['DOCID'],
                           document_ids=[row['DOCID'] for row in related], existing=True)
                return
            raise ReviewRequired('Ya hay comisiones en esta cuenta y fecha. Revisá el total o el concepto en Zeta.')
        if not related and details.get('marked_sources'):
            raise ReviewRequired('La planilla marca comisiones de este grupo como cargadas. Hace falta cotejarlas en Zeta.')
    def same_movement(row):
        return (row['DOCFECHA1'] == day and row['CMPIDDOC'] == doc_type and
                folded(row[account_column]) == folded(expected_account) and row['MNDSIMDOC'] == currency_label and
                folded(row['DOCCONCEPTO']) == folded(description) and local_amount(row['DOCTOTAL']) == amount)

    ignored = set(assigned_documents) | set(details.get('fee_previous_documents', ()))
    if details.get('individual_fee') and 'fee_existing_limit' in details and not last:
        existing = {row['DOCID'] for row in rows if same_movement(row)}
        if len(existing) > details['fee_existing_limit']:
            raise ReviewRequired('Aparecieron más comisiones en Zeta después del cotejo inicial.')
        details['fee_previous_documents'] = sorted(existing)
        ignored.update(existing)

    def matching(rows):
        return [row for row in rows if row['DOCID'] not in ignored and same_movement(row)]

    candidates = matching(rows)
    owned = candidates if last == 'movement_intent' else []
    if not owned:
        if candidates or last:
            raise ReviewRequired('Hay un egreso parecido o un guardado pendiente. Revisá Zeta antes de continuar.')
        page.locator('#DDO_AGAGREGARContainer_btnGroupDrop').click()
        page.get_by_role('link', name='Débito' if bank else 'Egreso', exact=True).click()
        wait_path(page, form)
        if bank:
            control = page.locator('#CUENTAID')
            labels = [label.strip() for label in control.locator('option').all_text_contents()
                      if label.strip().startswith(details['account'] + ' - ' + currency_label + ' - ')]
            if len(labels) != 1:
                raise ReviewRequired('No se identificó la cuenta bancaria por nombre y moneda.')
            control.select_option(label=labels[0])
        else:
            page.locator('#MNDIDDOC').select_option(currency)
        page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
        select_from_prompt(page, '#CONCEPTOIDDOC', 'conceptosgastosprompt', concept, lambda prompt:
                           prompt.get_by_text(concept, exact=True).locator('xpath=ancestor::tr[1]')
                           .get_by_text(details['concept_code'], exact=True).locator('xpath=ancestor::tr[1]').locator('a'))
        page.wait_for_function("""code => {
            const value = document.querySelector('#CONCEPTOIDDOC')?.value?.trim();
            return value === code || value?.startsWith(code + ' - ');
        }""", arg=details['concept_code'])
        field(page, '#DOCCONCEPTO', description)
        field(page, '#DOCTOTAL', details['amount'].replace('.', ','))
        page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
        field(page, '#DOCFECHA1', day)
        page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
        if page.locator('#DOCFECHA1').input_value() != day:
            field(page, '#DOCFECHA1', day)
            page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
        entered = [page.locator(selector).input_value() for selector in
                   ('#DOCFECHA1', '#DOCCONCEPTO', '#DOCREFERENCIA', '#DOCTOTAL')]
        entered_concept = page.locator('#CONCEPTOIDDOC').input_value().strip()
        code = details['concept_code']
        if entered_concept != code and not entered_concept.startswith(code + ' - '):
            raise ReviewRequired('Zeta cambió el concepto del egreso.')
        if entered[:3] != [day, description, ''] or local_amount(entered[3]) != amount:
            raise ReviewRequired('Zeta cambió la fecha, descripción o importe del egreso.')
        if not bank:
            cashbox = page.locator('#CAJAIDDOC')
            cashbox_code = administration_cashbox(page)
            cashbox.select_option(value=cashbox_code)
            page.wait_for_function('() => !gx.evt.processing && !gx.spa.isNavigating()')
            if cashbox.input_value() != cashbox_code:
                raise ReviewRequired('Zeta cambió la caja del egreso.')
        checkpoint('movement_intent')
        page.locator('#BTNTRN_ENTER').click()
        wait_path(page, listing)
        owned = matching(find())
        if not owned:
            page.reload(wait_until='domcontentloaded')
            owned = matching(find())
    if len(owned) != 1:
        raise ReviewRequired('No se identificó un único egreso con los datos aprobados.')
    row = owned[0]
    if (row['DOCFECHA1'] != day or row['CMPIDDOC'] != doc_type or folded(row[account_column]) != folded(expected_account)
            or row['MNDSIMDOC'] != currency_label or local_amount(row['DOCTOTAL']) != amount
            or folded(row['DOCCONCEPTO']) != folded(description)):
        raise ReviewRequired('El egreso guardado no coincide con el plan aprobado.')
    if row['CONCEPTONOMDOC'].casefold() != concept.casefold():
        checkpoint('recorded_review', document_id=row['DOCID'],
                   error='El egreso ya está cargado. El concepto de Zeta requiere revisión.')
        return False
    checkpoint('verified', document_id=row['DOCID'])


def run_payment(page, details, item_id, suppliers, checkpoint, last, saved_receipt_id=None):
    issued = date.fromisoformat(details['date'])
    if not date(2026, 6, 1) <= issued <= date.today():
        raise ReviewRequired('La fecha queda fuera del período de carga.')
    day = issued.strftime('%d/%m/%y')
    name = suppliers.get(details['supplier'])
    if not name:
        raise ReviewRequired('El proveedor ya no figura en el catálogo.')
    details['supplier_name'] = name
    reference = 'Cerecito ' + item_id[:20]
    currency = '1' if details['currency'] == 'UYU' else '2'
    widened = False

    def matching(rows):
        return [row for row in rows if row['PRVIDDOC'] == details['supplier'] and
                row['DOCFECHA1'] == day and row['CMPIDDOC'] == '25' and row['MNDIDDOC'] == currency and
                local_amount(row['DOCTOTAL']) == Decimal(details['amount'])]

    def find(allow_wide=False):
        nonlocal widened
        if not widened:
            matches = matching(receipt_list(page, day, name))
            if matches or not allow_wide:
                return matches
            widened = True
        end = min(date.today(), issued + timedelta(days=30))
        start = max(date(2026, 6, 1), end - timedelta(days=364))
        query = max(re.findall(r'\w+', name), key=len, default=name)
        return matching(receipt_list(page, start.strftime('%d/%m/%y'), query, end.strftime('%d/%m/%y')))

    matches = find(allow_wide=bool(last and not saved_receipt_id))
    if saved_receipt_id:
        owned = [row for row in matches if row['DOCID'] == saved_receipt_id]
        if not owned:
            raise ReviewRequired('El recibo guardado ' + saved_receipt_id + ' ya no figura en Zeta.')
    else:
        owned = [row for row in matches if row['DOCCONCEPTO'] == reference]
    if last and not owned and not saved_receipt_id:
        owned = [row for row in matches if not row['DOCCONCEPTO']]
    if not owned:
        if matches or last:
            raise ReviewRequired('Hay un recibo parecido o un guardado pendiente. Revisá Zeta antes de continuar.')
        add_receipt(page, day, details, name, checkpoint)
        owned = [row for row in find() if not row['DOCCONCEPTO']]
        if not owned:
            owned = [row for row in find(allow_wide=True) if not row['DOCCONCEPTO']]
    if len(owned) != 1:
        raise ReviewRequired('No se identificó un único recibo creado por Cerecito.')
    receipt = owned[0]
    if folded(receipt['CAJANOMDOC']) != folded(details['cashbox']):
        raise ReviewRequired('El recibo no figura en ' + details['cashbox'] + '.')
    receipt_id = receipt['DOCID']
    if not last or last == 'receipt_intent':
        checkpoint('receipt_saved', receipt_id=receipt_id)
    open_payment_details(page, receipt_id, find)

    def reopen():
        current = find()
        if not any(row['DOCID'] == receipt_id for row in current):
            raise ReviewRequired('Zeta salió de Formas de Pago y no se encontró el mismo recibo.')
        open_payment_details(page, receipt_id, find)

    debit_id = finish_payment(page, details, day, receipt_id, checkpoint, last, reopen)
    balance = local_amount(receipt['DOCSALDO'])
    checkpoint('verified', receipt_id=receipt_id, debit_id=debit_id, balance=str(balance))
