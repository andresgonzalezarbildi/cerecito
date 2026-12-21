"""Cruce de la última planilla con los reportes actuales antes de guardar en Zeta."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from tempfile import TemporaryDirectory

from cash_audit import EXPORTS, download_cash_report, open_export_listing, read_export
from cash_movements import BANK_ACCOUNTS, folded
from conciliar import amount, number, read_excel
from search_scope import SEARCH_START
from zeta_export import validate_export
from zeta_session import PURCHASES


def load_reports(page, config, company, directory, start, end, operations):
    reports = {}
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as temp:
        for op in operations:
            listing, label, identity = EXPORTS[op] if op != 'purchase' else (PURCHASES, 'Compras', None)
            try:
                open_export_listing(page, listing, label, config, company)
                filename = download_cash_report(page, temp, start, end)
                if op == 'purchase':
                    validate_export(filename, start=start.isoformat(), end=end.isoformat())
                    reports[op], _ = read_excel(filename, allow_empty=True)
                else:
                    reports[op] = read_export(filename, identity, start.isoformat(), end.isoformat())
            except Exception as error:
                raise ValueError(f'No se pudo cotejar {label} en Zeta. '
                                 f'{str(error).splitlines()[0]}') from error
    return reports


def fee_key(item):
    return item['date'], folded(BANK_ACCOUNTS[item['account']]), item['currency'], Decimal(item['amount'])


def individual_fee(item):
    return item['individual_bank_fee'] or (item['review'].get('plan') or {}).get('individual_fee', False)


def fee_availability(movements, bank_counts, reserved):
    groups = defaultdict(list)
    other_debits = set()
    for item in movements:
        if item.get('fee_group') or item['account'] not in BANK_ACCOUNTS or item['direction'] != 'out':
            continue
        key = fee_key(item)
        if individual_fee(item):
            groups[key].append(item)
        else:
            other_debits.add(key)

    available, blocked = {}, {}
    for key, group in groups.items():
        covered = sum(bool(item['colors']) or item['id'] in reserved for item in group)
        existing = bank_counts[key]
        free = max(0, len(group) - max(covered, existing))
        pending = sorted((item for item in group if not item['colors'] and item['id'] not in reserved),
                         key=lambda item: item['row'])
        if existing and key in other_debits:
            for item in pending:
                blocked[item['id']] = 'Un débito del mismo importe también coincide con otro movimiento de la planilla.'
            continue
        split = len(pending) - free
        for item in pending[:split]:
            blocked[item['id']] = (
                f'Zeta ya tiene {existing} de los {len(group)} débitos de esta fecha, cuenta e importe. '
                'El reporte no identifica individualmente las comisiones repetidas.'
            )
        for item in pending[split:]:
            available[item['id']] = existing
    return available, blocked


def check_batch(page, config, company, directory, movements, approved, suppliers, reserved, owned_receipts=()):
    today = date.today()
    valid, blocked = [], {}
    for item in approved:
        if SEARCH_START.isoformat() <= item['date'] <= today.isoformat():
            valid.append(item)
        else:
            blocked[item['id']] = 'La fecha queda fuera del período consultable en Zeta.'
    if not valid:
        return [], blocked

    start = max(SEARCH_START, date.fromisoformat(min(item['date'] for item in valid)) - timedelta(days=3))
    end = min(today, date.fromisoformat(max(item['date'] for item in valid)) + timedelta(days=3))
    ordinary = [item for item in valid if not individual_fee(item)]
    if ordinary:
        start = max(SEARCH_START, start.replace(day=1))

    reports = defaultdict(list)
    aux_error = None
    while start <= end:
        last = min(start + timedelta(days=364), end)
        bank = load_reports(page, config, company, directory, start, last, ['bank'])
        reports['bank'].extend(bank['bank'])
        if ordinary and aux_error is None:
            try:
                auxiliary = load_reports(page, config, company, directory, start, last,
                                         ['receipt', 'cash', 'purchase'])
            except ValueError as error:
                aux_error = str(error)
            else:
                for op in ('receipt', 'cash', 'purchase'):
                    reports[op].extend(auxiliary[op])
        start = last + timedelta(days=1)

    bank_counts = Counter((row['date'], row['identity'], row['currency'], row['amount'])
                          for row in reports['bank'] if row['kind'] == 'egreso bancario')
    live_fees, fee_blocks = fee_availability(movements, bank_counts, reserved)
    receipts = defaultdict(list)
    for row in reports.get('receipt', ()):
        if row['kind'] == 'recibo de pago':
            receipts[row['currency'], row['amount']].append(row)
    cash_expenses = defaultdict(list)
    for row in reports.get('cash', ()):
        if row['kind'] == 'egreso de caja':
            cash_expenses[row['currency'], row['amount']].append(row)
    purchases = [row for row in reports.get('purchase', ()) if 'contado' in folded(row['tipo'])]

    checked = []
    for item in valid:
        item_id = item['id']
        if individual_fee(item):
            if item_id in live_fees:
                checked.append((item, live_fees[item_id]))
            else:
                blocked[item_id] = fee_blocks.get(item_id, 'Esta comisión requiere revisión antes de la carga.')
            continue

        if aux_error:
            blocked[item_id] = aux_error
            continue

        plan = item['review']['plan']
        day, currency, total = item['date'], plan['currency'], Decimal(plan['amount'])
        source_total = Decimal(item['amount'])
        supplier = folded(suppliers.get(plan.get('supplier'), ''))
        account = BANK_ACCOUNTS.get(item['account'])
        bank_account = account or plan['account']
        bank_match = any(bank_counts[day, folded(bank_account), ccy, value]
                         for ccy, value in {(currency, total), (item['currency'], source_total)})
        nearby = {str(date.fromisoformat(day) + timedelta(days=offset)) for offset in range(-3, 4)}
        cash_match = any(row['date'] == day or
                         (row['date'] in nearby and row['identity'] == folded(item['concept']))
                         for ccy, value in {(currency, total), (item['currency'], source_total)}
                         for row in cash_expenses[ccy, value])
        receipt_match = any(
            row['date'] in nearby and (row['identity'] == supplier if supplier else row['date'] == day)
            for value in {total, source_total} for row in receipts[currency, value]
        )
        references = {number(ref) for ref in item.get('references', ())}
        purchase_match = any(
            row['moneda'] == currency and (
                row['numero'] in references or
                (row['fecha'] in nearby and amount(row['total']) in {total, source_total} and
                 (not account or folded(row['nombre']) == supplier))
            )
            for row in purchases
        )
        cash_match = cash_match and (not account or plan['account'] == 'Caja Principal')
        # El recibo parcial identificado se reabre por ID y verifica su vínculo antes de guardar.
        resume_receipt = (item_id in owned_receipts and plan.get('operation', 'receipt') == 'receipt'
                          and plan['account'] != 'Caja Principal' and not bank_match)
        if not resume_receipt and (bank_match or cash_match or receipt_match or purchase_match):
            sources = []
            if bank_match:
                sources.append('Banco')
            if cash_match:
                sources.append('Caja')
            if receipt_match:
                sources.append('Recibos')
            if purchase_match:
                sources.append('Compras contado')
            blocked[item_id] = ('Ya hay un comprobante coincidente o relacionado en Zeta (' +
                                ', '.join(sources) + '). Revisá la vinculación antes de cargar.')
        else:
            checked.append((item, None))
    return checked, blocked
