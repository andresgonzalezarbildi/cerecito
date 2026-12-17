'use strict';
const statusMessage = document.querySelector('#cash-status');
const filter = document.querySelector('#cash-filter');
const file = document.querySelector('#cash-file');
const rows = document.querySelector('#cash-rows');
const suppliers = document.querySelector('#cash-suppliers');
const concepts = document.querySelector('#cash-concepts');
const catalogFields = new Map();
const planColor = document.querySelector('#plan-color');
const planStatus = document.querySelector('#plan-status');
const planOrder = document.querySelector('#plan-order');
const executeButton = document.querySelector('#cash-execute');
const downloadButton = document.querySelector('#cash-download');
const resultScope = document.querySelector('#cash-result-scope');
const resultOrder = document.querySelector('#cash-result-order');
const batchStatus = document.querySelector('#cash-batch-status');
const auditButton = document.querySelector('#cash-audit');
const auditStatus = document.querySelector('#cash-audit-status');
const auditFilter = document.querySelector('#cash-audit-filter');
const auditZipFile = document.querySelector('#cash-audit-zip');
let token;
let data;
let executing = false;
let lastBatch;
let auditing = false;
let auditRows = [];
let zipAudit = null;

function setCatalogOptions(list, entries) {
  const labels = new Map(entries.map(({code, name}) => [String(code), name ? name + ' · ' + code : String(code)]));
  const codes = new Map([...labels].map(([code, label]) => [label, code]));
  const names = new Map();
  for (const {code, name} of entries) {
    if (!name) continue;
    const key = name.trim().toLocaleLowerCase('es');
    names.set(key, names.has(key) ? '' : String(code));
  }
  catalogFields.set(list, {labels, codes, names});
  list.replaceChildren(...[...labels.values()].map(label => new Option(label, label)));
}

function catalogLabel(list, code) {
  return catalogFields.get(list).labels.get(code) || code || '';
}

function catalogCode(list, value) {
  const {labels, codes, names} = catalogFields.get(list);
  const text = value.trim();
  return codes.get(text) || (labels.has(text) ? text : names.get(text.toLocaleLowerCase('es')) || '');
}

function approvedIds() {
  const completed = new Set(data.execution.filter(event => ['verified', 'recorded_review'].includes(event.action)).map(event => event.movement_id));
  return data.movements.filter(item => item.review.plan && !item.review.skipped && !completed.has(item.id) &&
    !item.fee_group && !item.marked_green && !item.individual_bank_fee && !item.review.plan.individual_fee)
    .map(item => item.id);
}

function pendingFeeIds() {
  const completed = new Set(data.execution.filter(event =>
    ['verified', 'recorded_review'].includes(event.action)).map(event => event.movement_id));
  const covered = new Set(data.covered_fee_rows || []);
  return data.movements.filter(item => (item.individual_bank_fee || item.review.plan?.individual_fee) &&
    !item.review.skipped && !item.colors?.length && !covered.has(item.id) && !completed.has(item.id))
    .map(item => item.id);
}

function zetaBusy() {
  return executing || auditing;
}

function updateZetaButtons() {
  const busy = zetaBusy() || !data;
  executeButton.disabled = busy || (approvedIds().length === 0 && pendingFeeIds().length === 0);
  auditButton.disabled = busy;
  auditZipFile.disabled = busy;
}

function renderResults() {
  const body = document.querySelector('#cash-verified');
  body.replaceChildren();
  const batch = resultScope.value === 'batch' && lastBatch;
  const events = batch ? data.execution.slice(batch.start) : data.execution;
  const latest = new Map(events.map(event => [event.movement_id, event]));
  const progress = new Map();
  for (const event of data.execution) {
    const {movement_id: id, action, details} = event;
    if (action === 'retry_deleted_receipt' || action === 'verified' || action === 'recorded_review') {
      progress.delete(id);
    } else if (action !== 'execution_error') {
      progress.set(id, {...progress.get(id), ...details, action});
    }
  }
  const movements = new Map(data.movements.map(item => [item.id, item]));
  const ids = batch ? [...batch.ids] : [...latest.keys()].reverse();
  const resultField = (id, field) => latest.get(id)?.details[field] ||
    movements.get(id)?.review.plan?.[field] || movements.get(id)?.[field] || '';
  ids.sort((left, right) => {
    if (resultOrder.value === 'account') {
      const byAccount = resultField(left, 'account').localeCompare(resultField(right, 'account'), 'es');
      if (byAccount) return byAccount;
    }
    return resultField(right, 'date').localeCompare(resultField(left, 'date'));
  });
  let loaded = 0;
  let existing = 0;
  let partial = 0;
  let pending = 0;
  for (const id of ids) {
    const event = latest.get(id);
    const movement = movements.get(id);
    const item = event?.details || movement?.review.plan || {};
    const verified = event?.action === 'verified';
    const prior = progress.get(id);
    const recorded = event?.action === 'recorded_review';
    const partialLoad = !verified && !recorded && Boolean(prior?.receipt_id);
    const stage = {
      receipt_intent: 'Guardado del recibo sin confirmar.',
      receipt_saved: prior?.account === 'Caja Principal' ?
        'Recibo guardado. Falta verificar la forma de pago.' :
        'Recibo guardado. Falta crear y vincular el débito bancario.',
      debit_intent: 'Recibo guardado. Guardado del débito bancario sin confirmar.',
      debit_saved: 'Recibo y débito guardados. Falta confirmar la forma de pago.',
      movement_intent: 'Guardado del movimiento sin confirmar.'
    }[prior?.action];
    const state = verified ? (item.existing ? 'Ya existía en Zeta' : 'Cargado y verificado') :
      recorded ? 'Cargado · revisar' :
      partialLoad ? 'Carga parcial' :
      event?.action === 'execution_error' ? 'Requiere revisión' : 'Pendiente de verificar';
    if (partialLoad) partial++;
    else if (!verified) pending++;
    else if (item.existing) existing++;
    else loaded++;
    const row = body.insertRow();
    row.className = verified ? 'cash-result-verified' : 'cash-result-pending';
    const invoices = (item.invoices || []).map(invoice => invoice.invoice).join(', ');
    const application = verified && item.receipt_id ? [invoices, 'Saldo del recibo ' + item.balance].filter(Boolean).join(' · ') :
      item.description;
    const detail = [stage, item.error || application].filter(Boolean).join(' · ');
    for (const value of [state, item.date || prior?.date || movement?.date,
      item.supplier_name || item.concept_name || prior?.supplier_name || movement?.concept,
      item.amount ? item.amount + ' ' + item.currency : '', item.account === 'Caja Principal' ? (item.cashbox || (prior ? 'Caja Principal' : 'Caja Administración')) : item.account,
      item.document_ids?.join(', ') || item.receipt_id || item.document_id || prior?.receipt_id || prior?.document_id,
      item.debit_id || prior?.debit_id, detail]) row.insertCell().textContent = value || '';
  }
  document.querySelector('#cash-result-summary').textContent = ids.length ?
    loaded + ' cargados y verificados · ' + existing + ' ya existentes · ' +
    partial + ' con carga parcial · ' + pending + ' pendientes o para revisar' :
    'Todavía no hay resultados de carga.';
  updateZetaButtons();
}

async function request(action, payload) {
  const response = await fetch('/api/cash/' + action, {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Cerecito-Token': token},
    body: JSON.stringify(payload),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

function planInput(cell, label, element) {
  element.setAttribute('aria-label', label);
  cell.append(element);
  return element;
}

function renderPlan() {
  if (!data) return;
  const body = document.querySelector('#plan-rows');
  body.replaceChildren();
  const latest = new Map(data.execution.map(event => [event.movement_id, event]));
  const statusOf = movement => {
    const action = latest.get(movement.id)?.action;
    if (action === 'verified' || action === 'recorded_review') return 'processed';
    if (movement.marked_green) return 'marked';
    if (movement.review.skipped) return 'pending';
    if (action === 'execution_error') return 'review';
    return movement.review.plan ? 'approved' : 'pending';
  };
  const candidates = data.movements.filter(movement => {
    const group = movement.review.group || movement.group;
    const marked = Boolean(movement.colors?.length);
    const status = statusOf(movement);
    const showStatus = planStatus.value === 'all' || status === planStatus.value ||
      (planStatus.value === 'pending' && status === 'review');
    return showStatus && movement.direction === 'out' && ['review', 'supplier', 'other'].includes(group) &&
      (planColor.value === 'all' || marked === (planColor.value === 'marked'));
  });
  if (planOrder.value !== 'original') {
    const priority = movement => {
      const status = statusOf(movement);
      if (status === 'processed') return 2;
      const group = status === 'review' ? 'pending' : status;
      return group === planOrder.value ? 0 : 1;
    };
    candidates.sort((left, right) => priority(left) - priority(right));
  }
  document.querySelector('#plan-count').textContent =
    candidates.length + ' movimientos para revisar · ' +
    candidates.filter(movement => statusOf(movement) === 'approved').length + ' aprobados · ' +
    candidates.filter(movement => movement.review.skipped).length + ' salteados';
  for (const movement of candidates) {
    const row = body.insertRow();
    let saved = movement.review.plan;
    const suggestion = movement.suggested_plan || {};
    row.insertCell().textContent = movement.date + ' · ' + movement.sheet + ' · fila ' +
      movement.row + ' · ' + movement.concept;
    const operation = planInput(row.insertCell(), 'Tipo de operación', document.createElement('select'));
    operation.add(new Option('Recibo a proveedor', 'receipt'));
    operation.add(new Option('Movimiento bancario', 'bank'));
    operation.add(new Option('Movimiento de caja', 'cash'));
    const cashSource = movement.account.startsWith('caja ');
    operation.value = saved?.operation || (saved ? 'receipt' : suggestion.operation) ||
      ((movement.review.group || movement.group) === 'other' && !movement.suggested_supplier ?
        (cashSource ? 'cash' : 'bank') : 'receipt');
    const supplier = planInput(row.insertCell(), 'Proveedor', document.createElement('input'));
    supplier.setAttribute('list', suppliers.id);
    supplier.placeholder = 'Nombre o código del proveedor';
    supplier.value = catalogLabel(suppliers,
      saved?.supplier || movement.review.supplier || suggestion.supplier || movement.suggested_supplier);
    const concept = planInput(supplier.parentElement, 'Concepto de egreso', document.createElement('input'));
    concept.setAttribute('list', concepts.id);
    concept.placeholder = 'Nombre o código del concepto';
    concept.value = catalogLabel(concepts, saved?.concept_code || suggestion.concept_code);
    const amount = planInput(row.insertCell(), 'Importe', document.createElement('input'));
    amount.type = 'number';
    amount.step = '0.01';
    amount.min = '0.01';
    amount.value = saved?.amount || movement.amount;
    const currency = planInput(row.insertCell(), 'Moneda', document.createElement('select'));
    currency.add(new Option('UYU'));
    currency.add(new Option('USD'));
    currency.value = saved?.currency || suggestion.currency || movement.currency;
    const account = planInput(row.insertCell(), 'Cuenta', document.createElement('select'));
    const actionCell = row.insertCell();
    const state = document.createElement('strong');
    state.className = 'cash-plan-state';
    const action = document.createElement('span');
    const approve = document.createElement('button');
    const skip = document.createElement('button');
    actionCell.append(state, action, ' ', approve, ' ', skip);
    const event = latest.get(movement.id);
    const terminal = ['verified', 'recorded_review'].includes(event?.action);
    const needsReview = ['execution_error', 'recorded_review'].includes(event?.action);
    const update = () => {
      const cash = account.value === 'Caja Principal';
      const receipt = operation.value === 'receipt';
      supplier.hidden = !receipt;
      concept.hidden = receipt;
      const code = receipt ? catalogCode(suppliers, supplier.value) : catalogCode(concepts, concept.value);
      action.textContent = receipt ? (cash ? 'Recibo en efectivo' : 'Recibo y débito bancario') :
        (cash ? 'Egreso de Caja Administración' : 'Débito bancario sin recibo');
      const unchanged = saved && (saved.operation || 'receipt') === operation.value &&
        code === (receipt ? saved.supplier : saved.concept_code) &&
        Number(amount.value) === Number(saved.amount) && currency.value === saved.currency &&
        account.value === saved.account;
      const skipped = movement.review.skipped;
      row.dataset.state = movement.marked_green || skipped ? 'skipped' : needsReview ? 'review' :
        unchanged || terminal ? 'approved' : 'pending';
      state.textContent = terminal ? (event.action === 'verified' ? 'Verificado' : 'Cargado · revisar') :
        movement.marked_green ? 'Marcado en verde · excluido de la carga' :
          skipped ? 'Pendiente · salteado' : needsReview ? 'Requiere revisión' : unchanged ? 'Aprobado' : 'Pendiente';
      approve.textContent = 'Confirmar';
      approve.hidden = Boolean(unchanged) || Boolean(skipped) || terminal || movement.marked_green;
      approve.disabled = executing ||
        data.execution.some(event => event.movement_id === movement.id && event.action !== 'execution_error') ||
        !code || !amount.value || !amount.validity.valid;
      skip.textContent = skipped ? 'Volver a incluir' : 'Saltear';
      skip.hidden = terminal || movement.marked_green;
      skip.disabled = executing;
    };
    const setAccounts = preferred => {
      const bank = currency.value === 'UYU' ? 'ITAU CC Pesos' : 'ITAU CC USD';
      const accounts = operation.value === 'bank' ? [bank] :
        operation.value === 'cash' ? ['Caja Principal'] : ['Caja Principal', bank];
      account.replaceChildren(...accounts.map(value => new Option(value === 'Caja Principal' ? 'Caja Administración' : value, value)));
      account.value = accounts.includes(preferred) ? preferred : accounts[accounts.length - 1];
      update();
    };
    setAccounts(saved?.account || suggestion.account || (cashSource ? 'Caja Principal' : 'bank'));
    currency.addEventListener('change', () => setAccounts(account.value));
    operation.addEventListener('change', () => setAccounts(account.value));
    for (const field of [supplier, concept, amount, account]) field.addEventListener('input', update);
    skip.addEventListener('click', async () => {
      skip.disabled = true;
      try {
        const result = await request('defer', {id: movement.id, skipped: !movement.review.skipped});
        movement.review.skipped = result.skipped;
        renderPlan();
        renderResults();
      } catch (error) {
        skip.disabled = false;
        statusMessage.textContent = error.message;
      }
    });
    approve.addEventListener('click', async () => {
      approve.disabled = true;
      try {
        const result = await request('approve', {
          id: movement.id, supplier: catalogCode(suppliers, supplier.value), amount: amount.value,
          currency: currency.value, account: account.value, operation: operation.value,
          concept_code: catalogCode(concepts, concept.value),
        });
        saved = movement.review.plan = result.plan;
        movement.review.group = saved.operation === 'receipt' ? 'supplier' : 'other';
        movement.review.skipped = false;
        document.querySelector('#plan-count').textContent =
          candidates.length + ' movimientos para revisar · ' +
          candidates.filter(item => statusOf(item) === 'approved').length + ' aprobados · ' +
          candidates.filter(item => item.review.skipped).length + ' salteados';
        update();
        renderResults();
        statusMessage.textContent = 'Plan aprobado y guardado en Cerecito.';
        if (planStatus.value !== 'all' || planOrder.value !== 'original') renderPlan();
      } catch (error) {
        approve.disabled = false;
        statusMessage.textContent = error.message;
      }
    });
  }
}

function render() {
  if (!data) return;
  const fragment = document.createDocumentFragment();
  for (const movement of data.movements) {
    const group = movement.review.group || movement.group;
    if (filter.value && group !== filter.value) continue;
    const row = fragment.appendChild(document.createElement('tr'));
    row.insertCell().textContent = movement.date;
    row.insertCell().textContent = movement.sheet;
    const concept = row.insertCell();
    concept.textContent = movement.concept;
    concept.title = movement.filename + ' · fila ' + movement.row;
    const sign = movement.direction === 'out' ? '−' : '+';
    row.insertCell().textContent = sign + movement.amount + ' ' + movement.currency;
    const form = row.insertCell().appendChild(document.createElement('form'));
    const category = document.createElement('select');
    category.setAttribute('aria-label', 'Clasificación');
    for (const [value, label] of Object.entries(data.groups)) category.add(new Option(label, value));
    category.value = group;
    const supplier = document.createElement('input');
    supplier.setAttribute('list', suppliers.id);
    supplier.setAttribute('aria-label', 'Proveedor');
    supplier.placeholder = 'Nombre o código del proveedor';
    supplier.value = catalogLabel(suppliers, movement.review.supplier || movement.suggested_supplier);
    const remember = document.createElement('input');
    remember.type = 'checkbox';
    const label = document.createElement('label');
    label.append(remember, ' Recordar proveedor');
    const save = document.createElement('button');
    save.textContent = 'Guardar revisión';
    const toggleSupplier = () => {
      supplier.hidden = label.hidden = category.value !== 'supplier';
      supplier.required = !supplier.hidden;
    };
    form.append(category, supplier, label, save);
    category.addEventListener('change', toggleSupplier);
    toggleSupplier();
    form.addEventListener('submit', async event => {
      event.preventDefault();
      save.disabled = true;
      try {
        await request('review', {id: movement.id, group: category.value, supplier: catalogCode(suppliers, supplier.value), remember: remember.checked});
        await refresh();
        statusMessage.textContent = 'Revisión guardada.';
      } catch (error) {
        statusMessage.textContent = error.message;
      } finally {
        save.disabled = false;
      }
    });
  }
  rows.replaceChildren(fragment);
}

async function refresh() {
  data = await request('list', {});
  renderResults();
  const selection = filter.value;
  filter.replaceChildren(new Option('Todos', ''));
  for (const [value, label] of Object.entries(data.groups)) filter.add(new Option(label, value));
  filter.value = selection;
  setCatalogOptions(suppliers, data.suppliers);
  setCatalogOptions(concepts, data.concepts);
  const fees = document.querySelector('#bank-fee-rows');
  fees.replaceChildren();
  downloadButton.disabled = !data.has_workbook || executing;
  const covered = new Set(data.covered_fee_rows || []);
  const feeEvents = new Map(data.execution.map(event => [event.movement_id, event]));
  for (const fee of data.movements.filter(item => item.individual_bank_fee || item.review.plan?.individual_fee)) {
    const row = fees.insertRow();
    row.insertCell().textContent = fee.date;
    row.insertCell().textContent = fee.sheet;
    row.insertCell().textContent = fee.amount + ' ' + fee.currency;
    row.insertCell().textContent = fee.row;
    const event = feeEvents.get(fee.id);
    const plan = fee.review.plan;
    const state = row.insertCell();
    const blocked = fee.review.skipped || fee.colors?.length || covered.has(fee.id);
    state.textContent = event?.action === 'verified' ? 'Verificado' :
      covered.has(fee.id) ? 'Incluida en un grupo anterior' :
      fee.colors?.length ? 'Marcada en el Excel' :
      fee.review.skipped ? 'Salteada' :
      event?.action === 'recorded_review' || event?.action === 'execution_error' ? 'Requiere revisión' :
      plan ? 'Confirmada' : 'Pendiente';
    if (!blocked && !['verified', 'recorded_review'].includes(event?.action)) {
      const button = document.createElement('button');
      button.textContent = plan ? 'Cargar comisión' : 'Confirmar';
      button.disabled = zetaBusy();
      state.append(' ', button);
      button.addEventListener('click', async () => {
        if (zetaBusy()) return;
        if (plan) {
          await executeSelected([], [fee.id]);
          return;
        }
        button.disabled = true;
        try {
          await request('approve-fee', {id: fee.id});
          await refresh();
        } catch (error) {
          button.disabled = false;
          statusMessage.textContent = error.message;
        }
      });
    }
  }
  render();
  renderPlan();
}

resultScope.addEventListener('change', renderResults);
resultOrder.addEventListener('change', renderResults);
document.querySelector('#cash-refresh-results').addEventListener('click', async () => {
  try {
    await refresh();
  } catch (error) {
    document.querySelector('#cash-result-summary').textContent = 'No se pudo actualizar: ' + error.message;
  }
});

async function downloadMarkedWorkbook() {
  const response = await fetch('/api/cash/download', {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Cerecito-Token': token},
    body: '{}',
  });
  if (!response.ok) throw new Error((await response.json()).error);
  const encodedName = response.headers.get('Content-Disposition')?.split("filename*=UTF-8''")[1];
  saveDownload(await response.blob(), encodedName ? decodeURIComponent(encodedName) : 'Caja - cargados.xlsx');
}

function saveDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

downloadButton.addEventListener('click', async () => {
  try {
    await downloadMarkedWorkbook();
  } catch (error) {
    batchStatus.textContent = error.message;
  }
});

async function executeSelected(ids, feeIds) {
  const batchIds = [...ids, ...feeIds];
  if (!batchIds.length || zetaBusy()) return;
  const description = [
    ids.length ? ids.length + (ids.length === 1 ? ' movimiento confirmado' : ' movimientos confirmados') : '',
    feeIds.length ? feeIds.length + (feeIds.length === 1 ? ' comisión pendiente' : ' comisiones pendientes') : '',
  ].filter(Boolean).join(' y ');
  if (!window.confirm('Cargar ' + description + ' en Zeta. ¿Continuar?')) return;
  lastBatch = {ids: batchIds, start: data.execution.length};
  resultScope.querySelector('option[value="batch"]').disabled = false;
  resultScope.value = 'batch';
  executing = true;
  updateZetaButtons();
  statusMessage.textContent = 'Cargando y verificando movimientos en Zeta…';
  batchStatus.textContent = statusMessage.textContent;
  try {
    const result = await request('execute', {ids, fee_ids: feeIds});
    statusMessage.textContent = result.error ? 'Lote detenido · ' + result.error :
      result.requires_review ? 'Lote terminado · ' + result.requires_review + ' para revisar.' :
      'Carga y verificación terminadas.';
    if (result.fee_warning) statusMessage.textContent += ' ' + result.fee_warning;
  } catch (error) {
    statusMessage.textContent = error.message;
  } finally {
    executing = false;
    updateZetaButtons();
    batchStatus.textContent = statusMessage.textContent;
    try {
      await refresh();
      if (data.has_workbook && data.execution.slice(lastBatch.start).some(event =>
        event.action === 'verified' && !event.details.existing && lastBatch.ids.includes(event.movement_id))) {
        try {
          await downloadMarkedWorkbook();
        } catch (error) {
          batchStatus.textContent += ' Podés volver a intentar la descarga con Descargar Excel marcado.';
        }
      }
    } catch (error) {
      document.querySelector('#cash-result-summary').textContent =
        'No se pudo actualizar el listado. Usá Actualizar resultados para volver a consultar. ' + error.message;
    }
    document.querySelector('#cash-results').focus();
  }
}

executeButton.addEventListener('click', () => executeSelected(approvedIds(), pendingFeeIds()));

function renderAuditRows() {
  const body = document.querySelector('#cash-audit-rows');
  body.replaceChildren();
  document.querySelector('#cash-audit-decisions').hidden = !zipAudit;
  for (const item of auditRows) {
    if (auditFilter.value === 'issues' && item.status === 'Bien') continue;
    if (!['all', 'issues'].includes(auditFilter.value) && auditFilter.value !== item.status) continue;
    const row = body.insertRow();
    for (const value of [item.status, item.date + ' · ' + item.source, item.name, item.account,
      item.amount + ' ' + item.currency, item.documents.join(', '), item.detail]) {
      row.insertCell().textContent = value;
    }
    if (!zipAudit) continue;
    const cell = row.insertCell();
    if (item.status === 'Bien') continue;
    const choice = zipAudit.decisions[item.key];
    if (choice) {
      cell.append({leave: 'Se deja así', correct: 'Enviado a revisión en Zeta', load: 'Verificado en Zeta'}[choice] + ' ');
    }
    if (choice === 'load') continue;
    const buttons = [['Corregir en Zeta', 'correct'], ['Dejar así', 'leave']];
    if (item.expected_movement) buttons.unshift(['Cargar faltante', 'load']);
    if (item.needs_plan || item.invoice_key && item.status === 'Faltante') {
      const link = document.createElement('a');
      link.href = item.needs_plan ? '#plan-heading' : '/?reviewInvoice=' + encodeURIComponent(item.invoice_key);
      link.textContent = item.needs_plan ? 'Revisar plan' : 'Revisar CFE';
      cell.append(link, ' ');
    }
    for (const [label, action] of buttons) {
      const button = document.createElement('button');
      button.textContent = label;
      button.disabled = zetaBusy() || choice === action && action === 'leave';
      button.addEventListener('click', async () => {
        if (zetaBusy()) return;
        if (action === 'load' && !window.confirm('¿Verificar y cargar este movimiento en Zeta?')) return;
        auditing = true;
        updateZetaButtons();
        renderAuditRows();
        try {
          const result = await request('audit-zip-decision', {audit_id: zipAudit.audit_id, key: item.key, choice: action});
          zipAudit.decisions[item.key] = result.choice;
          document.querySelector('#cash-audit-action-status').textContent = result.message;
          if (action === 'load') await refresh();
        } catch (error) {
          document.querySelector('#cash-audit-action-status').textContent = error.message;
        } finally {
          auditing = false;
          updateZetaButtons();
          renderAuditRows();
        }
      });
      cell.append(button, ' ');
    }
  }
}

function showAudit(result) {
  auditRows = result.rows;
  const counts = new Map();
  for (const item of auditRows) counts.set(item.status, (counts.get(item.status) || 0) + 1);
  const summary = ['Bien', 'Mal cargado', 'Faltante', 'Posible duplicado', 'Revisar']
    .map(label => label + ' ' + (counts.get(label) || 0)).join(' · ');
  const sources = result.sources ?
    ' · ' + result.sources.movements + ' movimientos de origen · ' + result.sources.invoices + ' CFE del lote activo' : '';
  auditStatus.textContent = result.start + ' a ' + result.end + ' · ' + summary + sources;
  document.querySelector('#cash-audit-report').hidden = false;
  document.querySelector('#cash-audit-action-status').textContent = '';
  auditFilter.value = 'issues';
}

auditFilter.addEventListener('change', renderAuditRows);
auditZipFile.addEventListener('change', async () => {
  const file = auditZipFile.files[0];
  if (!file || zetaBusy()) return;
  auditing = true;
  updateZetaButtons();
  zipAudit = null;
  document.querySelector('#cash-audit-report').hidden = true;
  auditStatus.textContent = 'Comparando los cuatro reportes del ZIP…';
  try {
    zipAudit = await request('audit-zip', {content: await readFileContent(file)});
    showAudit(zipAudit);
  } catch (error) {
    auditStatus.textContent = error.message;
  } finally {
    auditZipFile.value = '';
    auditing = false;
    updateZetaButtons();
    if (zipAudit) renderAuditRows();
  }
});
auditButton.addEventListener('click', async () => {
  if (zetaBusy()) return;
  auditing = true;
  updateZetaButtons();
  const report = document.querySelector('#cash-audit-report');
  report.hidden = true;
  auditStatus.textContent = 'Descargando recibos, caja y banco de Zeta y verificando los movimientos…';
  try {
    const result = await request('audit', {});
    zipAudit = null;
    showAudit(result);
    renderAuditRows();
    const {start, end, archive} = result;
    const bytes = Uint8Array.from(atob(archive), value => value.charCodeAt(0));
    saveDownload(new Blob([bytes], {type: 'application/zip'}), 'Excel-Zeta-' + start + '-a-' + end + '.zip');
  } catch (error) {
    auditStatus.textContent = error.message;
  } finally {
    auditing = false;
    updateZetaButtons();
  }
});

filter.addEventListener('change', render);
planColor.addEventListener('change', renderPlan);
planStatus.addEventListener('change', renderPlan);
planOrder.addEventListener('change', renderPlan);
function readFileContent(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(',')[1]);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}
file.addEventListener('change', async () => {
  const selected = file.files[0];
  if (!selected) return;
  file.disabled = true;
  try {
    const content = await readFileContent(selected);
    const result = await request('import', {filename: selected.name, content});
    await refresh();
    statusMessage.textContent = result.inserted + ' movimientos importados · ' + result.duplicates + ' ya importados · ' +
      result.marked_green + ' marcados en verde excluidos de la carga';
  } catch (error) {
    statusMessage.textContent = error.message || 'No se pudo leer el archivo.';
  } finally {
    file.value = '';
    file.disabled = false;
  }
});

fetch('/api/state').then(response => response.json()).then(state => {
  token = state.token;
  return refresh();
}).catch(error => { statusMessage.textContent = error.message; });
