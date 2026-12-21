"""Importación y revisión de movimientos de Caja e Itaú."""
from collections import Counter
from colorsys import rgb_to_hsv
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from posixpath import normpath
import re
from tempfile import NamedTemporaryFile
import unicodedata
from xml.dom import minidom
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook


GROUPS = {
    'review': 'Pendiente de revisión',
    'supplier': 'Pago a proveedor',
    'income': 'Ingreso',
    'transfer': 'Traspaso',
    'other': 'Otro movimiento',
    'bank_fee': 'Comisión bancaria',
}

BANK_ACCOUNTS = {'itau $': 'ITAU CC Pesos', 'itau u$s': 'ITAU CC USD'}
PLAN_TYPES = {'receipt': 'Recibo a proveedor', 'bank': 'Movimiento bancario', 'cash': 'Movimiento de caja'}


def is_green(color):
    red, green, blue = bytes.fromhex(color)
    hue, saturation, _ = rgb_to_hsv(red, green, blue)
    return 75 <= hue * 360 <= 155 and saturation >= 0.10


def marked_green(item):
    return any(is_green(color) for color in item.get('colors', ()))


def theme_colors(workbook):
    if not workbook.loaded_theme:
        return []
    theme = ElementTree.fromstring(workbook.loaded_theme)
    scheme = theme.find('.//{*}clrScheme')
    if scheme is None:
        return []
    names = ('lt1', 'dk1', 'lt2', 'dk2', 'accent1', 'accent2', 'accent3',
             'accent4', 'accent5', 'accent6', 'hlink', 'folHlink')
    colors = {entry.tag.rsplit('}', 1)[-1]: entry[0].get('lastClr', entry[0].get('val'))
              for entry in scheme if len(entry)}
    return [colors.get(name) for name in names]


def movement_colors(cells, indexed, theme):
    colors = set()
    for cell in cells[:5]:
        if not getattr(cell, 'has_style', False) or cell.fill.patternType != 'solid':
            continue
        fill = cell.fill.fgColor
        if fill.type == 'rgb':
            color = fill.rgb[-6:]
        elif fill.type == 'indexed':
            color = indexed[fill.indexed][-6:] if fill.indexed < len(indexed) else None
        elif fill.type == 'theme':
            color = theme[fill.theme] if fill.theme < len(theme) else None
        else:
            color = None
        if not color or fill.tint == 1:
            continue
        color = color.upper()
        if fill.tint == -1:
            color = '000000'
        elif color == 'FFFFFF':
            if fill.tint >= 0:
                continue
            shade = round(255 * (1 + fill.tint))
            color = f'{shade:02X}' * 3
        colors.add(color)
    return sorted(colors)


def preference_concept(value):
    return folded(re.sub(r'(?i)(?:\bf\s*\d+\b[ /,;-]*)+$', '', str(value or '')))

def folded(value):
    return ' '.join(''.join(
        char for char in unicodedata.normalize('NFKD', str(value or '').casefold())
        if not unicodedata.combining(char)
    ).split())


def money(value):
    amount = Decimal(str(value or 0))
    if not amount.is_finite():
        raise ValueError('Importe inválido.')
    return amount.quantize(Decimal('0.01'))


def classify(category, signed):
    if category == 'traspaso':
        return 'transfer'
    if signed > 0:
        return 'income'
    if category in {'rrhh', 'financieros'}:
        return 'other'
    return 'review'


def is_bank_fee(account, direction, concept):
    return account in BANK_ACCOUNTS and direction == 'out' and folded(concept) == 'comision'


def movement_key(item):
    balance = item['cells'][4 if item['account'].startswith('caja ') else 3]
    return (item['account'], item['date'], item['direction'], item['amount'], folded(item['concept']),
            str(money(balance)) if balance is not None else '')


def read_movements(content, filename):
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    occurrences = Counter()
    movements = []
    try:
        theme = theme_colors(workbook)
        for sheet in workbook:
            account = folded(sheet.title)
            if account not in {'caja $', 'caja u$s', 'itau $', 'itau u$s'}:
                continue
            cash = account.startswith('caja ')
            columns = ('fecha', 'concepto', 'debe', 'haber', 'saldo') if cash else (
                'fecha', 'debito', 'credito', 'saldo', 'referencia'
            )
            header_found = False
            for number, cells in enumerate(sheet.iter_rows(), 1):
                row = tuple(cell.value for cell in cells)
                if not header_found:
                    header_found = tuple(map(folded, row[:5])) == columns
                    continue
                if not row or row[0] is None:
                    continue
                if not isinstance(row[0], (date, datetime)):
                    raise ValueError(f'Fecha inválida en {sheet.title}, fila {number}.')
                first, second = money(row[2 if cash else 1]), money(row[3 if cash else 2])
                if min(first, second) < 0 or (first != 0) == (second != 0):
                    raise ValueError(f'Entrada y salida ambiguas en {sheet.title}, fila {number}.')
                signed = first - second if cash else second - first
                direction = 'in' if signed > 0 else 'out'
                concept = str(row[1 if cash else 4] or '').strip()
                category = str(row[5] or '') if len(row) > 5 else ''
                references = re.findall(r'(?i)\bf\s*/?\s*(\d+)\b', concept) if cash else []
                item = {
                    'filename': filename, 'sheet': sheet.title,
                    'row': number, 'date': row[0].isoformat()[:10],
                    'currency': 'USD' if 'u$s' in account else 'UYU',
                    'account': account, 'concept': concept, 'amount': str(abs(signed)),
                    'direction': direction, 'category': category,
                    'group': ('bank_fee' if is_bank_fee(account, direction, concept)
                              else classify(folded(category), signed)),
                    'references': references,
                    'cells': [value.isoformat() if isinstance(value, date) else value for value in row],
                    'colors': movement_colors(cells, workbook._colors, theme),
                }
                key = movement_key(item)
                occurrences[key] += 1
                item['id'] = sha256(json.dumps([key, occurrences[key]]).encode()).hexdigest()
                movements.append(item)
            if not header_found:
                raise ValueError(f'No se encontró el encabezado de movimientos en {sheet.title}.')
    finally:
        workbook.close()
    if not movements:
        raise ValueError('El archivo no contiene movimientos de Caja o Itaú reconocidos.')
    return movements


def import_movements(store, filename, content):
    company = store.company()
    movements = read_movements(content, filename)
    inserted = 0
    digest = sha256(content).hexdigest()
    directory = store.directory / 'entrada/caja'
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / (digest + '.xlsx')
    if not source.exists():
        with NamedTemporaryFile(dir=directory, delete=False) as stream:
            stream.write(content)
            temporary = Path(stream.name)
        try:
            os.replace(temporary, source)
        finally:
            temporary.unlink(missing_ok=True)
    source_rows = []
    colors = {}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = {}
        for row in db.execute('SELECT original FROM cash_movements WHERE company=? ORDER BY rowid', (company,)):
            original = json.loads(row['original'])
            if original.get('fee_group'):
                continue
            existing.setdefault(movement_key(original), []).append(original)
        occurrences = Counter()
        for item in movements:
            key = movement_key(item)
            matches = existing.get(key, [])
            index = occurrences[key]
            occurrences[key] += 1
            source_id = matches[index]['id'] if index < len(matches) else item['id']
            if item['colors']:
                colors[source_id] = item['colors']
            if index < len(matches):
                original = matches[index]
                source_rows.append([original['id'], item['sheet'], item['row']])
                if any(original.get(key) != item[key] for key in ('colors', 'filename', 'sheet', 'row')):
                    original.update({key: item[key] for key in ('colors', 'filename', 'sheet', 'row')})
                    db.execute('UPDATE cash_movements SET original=? WHERE company=? AND movement_id=?',
                               (json.dumps(original, ensure_ascii=False), company, original['id']))
                continue
            source_rows.append([item['id'], item['sheet'], item['row']])
            payload = json.dumps(item, ensure_ascii=False)
            added = db.execute(
                'INSERT OR IGNORE INTO cash_movements(company,movement_id,original) VALUES(?,?,?)',
                (company, item['id'], payload),
            ).rowcount
            if added:
                db.execute(
                    "INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'import',?)",
                    (company, item['id'], payload),
                )
                inserted += 1
        metadata = {'filename': Path(filename).name, 'digest': digest, 'rows': source_rows, 'colors': colors}
        db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'workbook_import',?)",
                   (company, digest, json.dumps(metadata, ensure_ascii=False)))
    return {'inserted': inserted, 'duplicates': len(movements) - inserted,
            'marked_green': sum(marked_green(item) for item in movements)}


def review_movements(store):
    company = store.company()
    catalog_names = {}
    for row in store.catalog():
        if row['kind'] == 'supplier':
            for name in {folded(name) for name in [row['name'], *row.get('synonyms', [])]}:
                catalog_names.setdefault(name, []).append(row['code'])
    with store.connect() as db:
        db.execute('BEGIN')
        workbook, source, source_rows = latest_workbook(db, company)
        colors = workbook_colors(store, source) if workbook else {}
        rows = db.execute('SELECT original, review FROM cash_movements WHERE company=? ORDER BY rowid DESC', (company,))
        suppliers = {
            (row['account'], row['concept']): row['supplier']
            for row in db.execute('SELECT * FROM cash_correspondences WHERE company=?', (company,))
        }
        preferences = {
            (row['account'], row['concept']): json.loads(row['preferences'])
            for row in db.execute('SELECT * FROM cash_plan_preferences WHERE company=?', (company,))
        }
        movements = []
        for row in rows:
            item = json.loads(row['original'])
            if not item.get('fee_group'):
                position = source_rows.get(item['id'])
                if position is None:
                    continue
                item.update(filename=source['filename'], sheet=position[0], row=position[1],
                            colors=colors.get(item['id'], []))
            item['marked_green'] = marked_green(item)
            if is_bank_fee(item['account'], item['direction'], item['concept']):
                item['group'] = 'bank_fee'
            item['review'] = json.loads(row['review'])
            item['individual_bank_fee'] = is_individual_bank_fee(item)
            item['suggested_supplier'] = suppliers.get((item['account'], folded(item['concept'])), '')
            exact_matches = catalog_names.get(preference_concept(item['concept']), [])
            if not item['suggested_supplier'] and len(exact_matches) == 1:
                item['suggested_supplier'] = exact_matches[0]
            item['suggested_plan'] = preferences.get((item['account'], preference_concept(item['concept'])), {})
            movements.append(item)
        covered = covered_fee_rows(db, company, movements)
    return {'movements': movements, 'groups': GROUPS, 'bank_fees': group_bank_fees(movements),
            'covered_fee_rows': sorted(covered), 'has_workbook': workbook is not None,
            'workbook_id': workbook['rowid'] if workbook else None,
            'workbook_filename': source['filename'] if source else None}


def covered_fee_rows(db, company, movements):
    started = {row[0] for row in db.execute(
        "SELECT DISTINCT movement_id FROM cash_events WHERE company=? "
        "AND action IN ('movement_intent','verified','recorded_review')", (company,))}
    return {source['id'] for item in movements if item['id'] in started
            for source in item.get('fee_group', [])}


def latest_workbook(db, company):
    row = db.execute(
        "SELECT rowid, details FROM cash_events WHERE company=? AND action='workbook_import' "
        "ORDER BY rowid DESC LIMIT 1", (company,),
    ).fetchone()
    if row is None:
        return None, None, {}
    source = json.loads(row['details'])
    return row, source, {key: (sheet, number) for key, sheet, number in source['rows']}


def workbook_colors(store, source, content=None):
    if 'colors' in source:
        return source['colors']
    if content is None:
        content = (store.directory / 'entrada/caja' / (source['digest'] + '.xlsx')).read_bytes()
    colors = {}
    for item, (key, sheet, number) in zip(
            read_movements(content, source['filename']), source['rows'], strict=True):
        if (item['sheet'], item['row']) != (sheet, number):
            raise ValueError('La última importación no coincide con las filas del Excel.')
        if item['colors']:
            colors[key] = item['colors']
    return colors


def marked_workbook(store):
    company = store.company()
    with store.connect() as db:
        db.execute('BEGIN')
        workbook, source, positions = latest_workbook(db, company)
        if workbook is None:
            raise ValueError('Importá primero el Excel de Caja y bancos.')
        events = db.execute(
            "SELECT movement_id,action,details FROM cash_events WHERE company=? AND rowid>? "
            "AND action IN ('verified','recorded_review','retry_deleted_receipt') ORDER BY rowid",
            (company, workbook['rowid']),
        )
        latest = {row['movement_id']: (row['action'], json.loads(row['details'])) for row in events}
        loaded = {key for key, (action, details) in latest.items()
                  if action == 'verified' and not details.get('existing')}
    original = (store.directory / 'entrada/caja' / (source['digest'] + '.xlsx')).read_bytes()
    marks = {}
    if loaded & positions.keys():
        painted = workbook_colors(store, source, original)
        for key, (sheet, number) in positions.items():
            if key in loaded and key not in painted:
                marks.setdefault(sheet, set()).add(str(number))
    return Path(source['filename']).stem + ' - cargados.xlsx', highlight_workbook(original, marks)


def highlight_workbook(original, marks):
    """Change the cell fill without rewriting values, formulas or other workbook parts."""
    if not marks:
        return original
    output = BytesIO()
    with ZipFile(BytesIO(original)) as source:
        def xml(path):
            return minidom.parseString(source.read(path))

        def elements(node, name):
            return node.getElementsByTagNameNS('*', name)

        workbook = xml('xl/workbook.xml')
        links = xml('xl/_rels/workbook.xml.rels')
        targets = {node.getAttribute('Id'): node.getAttribute('Target')
                   for node in elements(links, 'Relationship')}
        styles = xml('xl/styles.xml')
        fills = elements(styles, 'fills')[0]
        fill_id = len(elements(fills, 'fill'))
        namespace = fills.namespaceURI
        prefix = fills.prefix + ':' if fills.prefix else ''
        fill = styles.createElementNS(namespace, prefix + 'fill')
        pattern = styles.createElementNS(namespace, prefix + 'patternFill')
        pattern.setAttribute('patternType', 'solid')
        color = styles.createElementNS(namespace, prefix + 'fgColor')
        color.setAttribute('rgb', 'FF9FC5E8')
        pattern.appendChild(color)
        fill.appendChild(pattern)
        fills.appendChild(fill)
        fills.setAttribute('count', str(fill_id + 1))
        formats = elements(styles, 'cellXfs')[0]
        base_formats = list(elements(formats, 'xf'))
        cloned = {}
        replacements = {}
        for sheet in elements(workbook, 'sheet'):
            name = sheet.getAttribute('name')
            if name not in marks:
                continue
            relation = sheet.getAttributeNS(
                'http://schemas.openxmlformats.org/officeDocument/2006/relationships', 'id')
            target = targets[relation]
            part = target.lstrip('/') if target.startswith('/') else normpath('xl/' + target)
            worksheet = xml(part)
            columns = 'BCD' if folded(name).startswith('caja ') else 'BCDE'
            for row in elements(worksheet, 'row'):
                number = row.getAttribute('r')
                if number not in marks[name]:
                    continue
                addresses = {column + number for column in columns}
                for cell in elements(row, 'c'):
                    if cell.getAttribute('r') not in addresses:
                        continue
                    base = int(cell.getAttribute('s') or 0)
                    if base not in cloned:
                        style = base_formats[base].cloneNode(deep=True)
                        style.setAttribute('fillId', str(fill_id))
                        style.setAttribute('applyFill', '1')
                        cloned[base] = len(base_formats) + len(cloned)
                        formats.appendChild(style)
                    cell.setAttribute('s', str(cloned[base]))
            replacements[part] = worksheet.toxml(encoding='utf-8')
        formats.setAttribute('count', str(len(base_formats) + len(cloned)))
        replacements['xl/styles.xml'] = styles.toxml(encoding='utf-8')
        with ZipFile(output, 'w') as result:
            for entry in source.infolist():
                data = replacements[entry.filename] if entry.filename in replacements else source.read(entry)
                result.writestr(entry, data)
    return output.getvalue()


def group_bank_fees(movements):
    groups = {}
    for item in movements:
        if item.get('fee_group'):
            continue
        group = item.get('review', {}).get('group', item['group'])
        account = BANK_ACCOUNTS.get(item['account'])
        if group != 'bank_fee' or not account or item['direction'] != 'out':
            continue
        key = (item['date'], item['currency'], account)
        entry = groups.setdefault(key, {'amount': Decimal('0.00'), 'source_rows': [], 'marked_count': 0})
        entry['amount'] += Decimal(item['amount'])
        entry['marked_count'] += bool(item.get('colors'))
        entry['source_rows'].append({'id': item['id'], 'sheet': item['sheet'], 'row': item['row']})
    return [
        {'id': fee_group_id(day, currency, account),
         'date': day, 'currency': currency, 'account': account, 'amount': str(entry['amount']),
         'description': 'Comision', 'concept': 'Gastos bancarios', 'source_rows': entry['source_rows'],
         'marked_count': entry['marked_count']}
        for (day, currency, account), entry in sorted(groups.items())
    ]


def fee_group_id(day, currency, account):
    return sha256(json.dumps(['bank_fees', (day, currency, account)]).encode()).hexdigest()


def save_review(store, data):
    company = store.company()
    movement_id = data['id']
    group = data['group']
    supplier = str(data.get('supplier', '')).strip()
    if group not in GROUPS or (group == 'supplier' and not supplier):
        raise ValueError('Elegí una clasificación y confirmá el proveedor si corresponde.')
    if group == 'supplier' and supplier not in {
        row['code'] for row in store.catalog() if row['kind'] == 'supplier'
    }:
        raise ValueError('Elegí un proveedor del catálogo.')
    payload = json.dumps({'group': group, 'supplier': supplier if group == 'supplier' else ''})
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        assert_review_editable(db, company, movement_id)
        row = db.execute('SELECT original FROM cash_movements WHERE company=? AND movement_id=?',
                         (company, movement_id)).fetchone()
        if row is None:
            raise ValueError('No se encontró el movimiento.')
        original = json.loads(row['original'])
        if group == 'supplier' and original['direction'] != 'out':
            raise ValueError('Un ingreso no se puede clasificar como pago a proveedor.')
        if group == 'bank_fee' and (original['direction'] != 'out' or original['account'] not in BANK_ACCOUNTS):
            raise ValueError('Una comisión bancaria tiene que ser un débito de una cuenta bancaria.')
        db.execute('UPDATE cash_movements SET review=? WHERE company=? AND movement_id=?',
                   (payload, company, movement_id))
        db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'review',?)",
                   (company, movement_id, payload))
        if group == 'supplier' and data.get('remember') and original['concept']:
            db.execute('INSERT OR REPLACE INTO cash_correspondences VALUES(?,?,?,?)',
                       (company, original['account'], folded(original['concept']), supplier))
    return {'saved': True}


def approve_plan(store, data):
    company = store.company()
    operation = data.get('operation', 'receipt')
    if operation not in PLAN_TYPES:
        raise ValueError('Elegí un tipo de operación.')
    supplier = str(data.get('supplier', '')).strip()
    if operation == 'receipt' and supplier not in {row['code'] for row in store.catalog() if row['kind'] == 'supplier'}:
        raise ValueError('Elegí un proveedor del catálogo.')
    if operation != 'receipt':
        supplier = ''
    concept_code = str(data.get('concept_code', '')).strip() if operation != 'receipt' else ''
    if operation != 'receipt' and concept_code not in {
        row['code'] for row in store.catalog() if row['kind'] == 'concept'
    }:
        raise ValueError('Elegí un concepto del catálogo para el egreso.')
    amount = money(data['amount'])
    if amount <= 0:
        raise ValueError('El importe debe ser mayor a cero.')
    currency, account = data['currency'], data['account']
    bank = {'UYU': BANK_ACCOUNTS['itau $'], 'USD': BANK_ACCOUNTS['itau u$s']}
    if currency not in bank or account not in {'Caja Principal', bank[currency]}:
        raise ValueError('La cuenta debe corresponder a la moneda.')
    if (operation == 'bank' and account == 'Caja Principal') or (operation == 'cash' and account != 'Caja Principal'):
        raise ValueError('La cuenta debe corresponder al tipo de operación.')
    action = PLAN_TYPES[operation]
    if operation == 'receipt':
        action = 'Recibo de pago en efectivo' if account == 'Caja Principal' else 'Recibo de pago y débito bancario'
    plan = {'supplier': supplier, 'amount': str(amount), 'currency': currency, 'account': account,
            'action': action, 'operation': operation, 'concept_code': concept_code}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        assert_review_editable(db, company, data['id'])
        key = (company, data['id'])
        row = db.execute('SELECT original,review FROM cash_movements WHERE company=? AND movement_id=?', key).fetchone()
        if row is None:
            raise ValueError('No se encontró el movimiento.')
        original = json.loads(row['original'])
        _, source, source_rows = latest_workbook(db, company)
        if data['id'] not in source_rows:
            raise ValueError('El movimiento no pertenece al último Excel importado.')
        if data['id'] in workbook_colors(store, source):
            raise ValueError('El movimiento está marcado con color en el Excel.')
        if operation != 'receipt':
            description = original['concept'].strip()
            if not description:
                raise ValueError('El egreso necesita una descripción en la planilla.')
            if len(description) > 50:
                raise ValueError('La descripción supera los 50 caracteres que admite Zeta.')
            plan['description'] = description
        review = json.loads(row['review'])
        group = review.get('group', original['group'])
        if original['direction'] != 'out' or group in {'income', 'transfer', 'bank_fee'}:
            raise ValueError('Este movimiento requiere otro circuito.')
        review.update(group='supplier' if operation == 'receipt' else 'other', supplier=supplier, plan=plan)
        review.pop('skipped', None)
        db.execute('UPDATE cash_movements SET review=? WHERE company=? AND movement_id=?',
                   (json.dumps(review), *key))
        db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'approve_plan',?)",
                   (*key, json.dumps(plan)))
        concept = preference_concept(original['concept'])
        if data.get('remember', True) and concept:
            db.execute('INSERT OR REPLACE INTO cash_plan_preferences VALUES(?,?,?,?)',
                       (company, original['account'], concept, json.dumps({
                           key: plan[key] for key in ('operation', 'supplier', 'currency', 'account', 'concept_code')
                       })))
    return {'plan': plan}


def is_individual_bank_fee(movement):
    return (not movement.get('fee_group') and movement['account'] in BANK_ACCOUNTS
            and movement['direction'] == 'out'
            and movement['review'].get('group', movement['group']) == 'bank_fee')


def bank_fee_concept(catalog):
    concepts = [row for row in catalog
                if row['kind'] == 'concept' and folded(row['name']) == 'gastos bancarios']
    if len(concepts) != 1:
        raise ValueError('Elegí un único concepto Gastos bancarios en el catálogo de Zeta.')
    return concepts[0]['code']


def save_bank_fee_plan(db, company, movement, concept_code):
    movement_id = movement['id']
    assert_review_editable(db, company, movement_id)
    plan = {'supplier': '', 'amount': movement['amount'], 'currency': movement['currency'],
            'account': BANK_ACCOUNTS[movement['account']], 'operation': 'bank', 'action': 'Comisión bancaria',
            'concept_code': concept_code, 'description': 'Comision', 'individual_fee': True}
    db.execute('UPDATE cash_movements SET review=? WHERE company=? AND movement_id=?',
               (json.dumps({'group': 'bank_fee', 'plan': plan}), company, movement_id))
    db.execute("INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,'approve_plan',?)",
               (company, movement_id, json.dumps(plan)))
    return plan


def approve_bank_fee(store, movement_id):
    company = store.company()
    review = review_movements(store)
    movement = next((item for item in review['movements'] if item['id'] == movement_id), None)
    if not movement or not is_individual_bank_fee(movement):
        raise ValueError('No se encontró una comisión individual.')
    if movement['colors'] or movement_id in review['covered_fee_rows'] or movement['review'].get('skipped'):
        raise ValueError('La comisión está marcada, salteada o pertenece a un grupo ya procesado.')
    concept_code = bank_fee_concept(store.catalog())
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        plan = save_bank_fee_plan(db, company, movement, concept_code)
    return {'plan': plan}


def defer_movement(store, movement_id, skipped):
    company = store.company()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        key = (company, movement_id)
        row = db.execute('SELECT review FROM cash_movements WHERE company=? AND movement_id=?', key).fetchone()
        if row is None:
            raise ValueError('No se encontró el movimiento.')
        review = json.loads(row['review'])
        review['skipped'] = skipped
        db.execute('UPDATE cash_movements SET review=? WHERE company=? AND movement_id=?', (json.dumps(review), *key))
        db.execute('INSERT INTO cash_events(company,movement_id,action,details) VALUES(?,?,?,?)',
                   (*key, 'defer' if skipped else 'resume', '{}'))
    return {'skipped': skipped}


def assert_review_editable(db, company, movement_id):
    event = db.execute(
        "SELECT 1 FROM cash_events WHERE company=? AND movement_id=? "
        "AND action IN ('receipt_intent','movement_intent') LIMIT 1",
        (company, movement_id),
    ).fetchone()
    if event:
        raise ValueError('La carga ya se inició. Revisá o retomá el pago existente.')
