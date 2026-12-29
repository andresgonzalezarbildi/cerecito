'use strict';
const statusMessage = document.querySelector('#cash-status');
const filter = document.querySelector('#cash-filter');
const file = document.querySelector('#cash-file');
const importButton = document.querySelector('#cash-import-button');
const cancelButton = document.querySelector('#cash-cancel');
const workbookStatus = document.querySelector('#cash-workbook');
const allMovements = document.querySelector('#cash-all');
const allColor = document.querySelector('#cash-all-color');
const feeFilter = document.querySelector('#cash-fee-filter');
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
let token;
let data;
let executing = false;
let importing = false;
let cashTask;
let cancelling = false;
let taskTimer;
let lastBatch;
let auditing = false;
let auditRows = [];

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

function isFee(movement) {
  return movement.individual_bank_fee || movement.review.plan?.individual_fee;
}

function isPayment(movement) {
  const group = movement.review.group || movement.group;
  return !movement.fee_group && !isFee(movement) && movement.direction === 'out' &&
    ['review', 'supplier', 'other'].includes(group);
}

function completedIds() {
  return new Set(data.execution.filter(event => ['verified', 'recorded_review'].includes(event.action))
    .map(event => event.movement_id));
}

function approvedIds() {
  const completed = completedIds();
  return data.movements.filter(item => isPayment(item) && item.review.plan &&
    !item.review.skipped && !item.colors?.length && !completed.has(item.id)).map(item => item.id);
}

function pendingFeeIds() {
  const excluded = completedIds();
  for (const id of data.covered_fee_rows || []) excluded.add(id);
  return data.movements.filter(item => isFee(item) &&
    !item.review.skipped && !item.colors?.length && !excluded.has(item.id)).map(item => item.id);
}

function zetaBusy() {
  return executing || auditing || importing || Boolean(cashTask) || cancelling;
}

function emptyTable(body, columns, message) {
  body.insertRow().insertCell().colSpan = columns;
  body.rows[0].cells[0].textContent = message;
}

function matchesColor(item, value) {
  return value === 'all' || Boolean(item.colors?.length) === (value === 'marked');
}

function updateZetaButtons() {
  const busy = zetaBusy() || !data;
  importButton.disabled = !token || zetaBusy();
  file.disabled = importButton.disabled;
  const approved = data ? approvedIds().length : 0;
  const fees = data ? pendingFeeIds().length : 0;
  executeButton.disabled = busy || (!approved && !fees);
  auditButton.disabled = busy;
  cancelButton.disabled = !cashTask || cancelling || cashTask.cancelling;
  downloadButton.disabled = !data?.has_workbook || zetaBusy();
  document.querySelector('#cash-execute-summary').textContent = data?.has_workbook
    ? approved + ' pagos aprobados y ' + fees + ' comisiones para cotejar con Zeta antes de cargar.'
    : 'Importá un Excel para preparar la carga.';
}

function updateWorkbookSummary() {
  const movements = data.movements.filter(item => !item.fee_group);
  const payments = movements.filter(isPayment);
  const feeCount = movements.filter(isFee).length;
  workbookStatus.textContent = data.has_workbook
    ? 'Archivo activo: ' + data.workbook_filename + ' · ' + movements.length + ' movimientos'
    : 'Todavía no hay un Excel importado.';
  document.querySelector('#cash-plan-link').textContent = 'Pagos y egresos (' +
    payments.filter(item => !item.colors?.length).length + ' sin color)';
  document.querySelector('#cash-fees-link').textContent = 'Comisiones (' + feeCount + ')';
  document.querySelector('#cash-all-link').textContent = 'Todos los movimientos (' + movements.length + ')';
}

function renderResults() {
  if (!data) return;
  const body = document.querySelector('#cash-verified');
  body.replaceChildren();
  const batch = resultScope.value === 'batch' && lastBatch;
  const current = new Set(data.movements.map(item => item.id));
  const events = batch ? data.execution.slice(batch.start) : resultScope.value === 'current'
    ? data.execution.filter(event => current.has(event.movement_id)) : data.execution;
  const latest = new Map(events.map(event => [event.movement_id, event]));
  const progress = new Map();
  for (const event of data.execution) {
    const {movement_id: id, action, details} = event;
    if (action === 'retry_deleted_receipt' || action === 'verified' || action === 'recorded_review') {
      progress.delete(id);
    } else if (!['execution_error', 'preflight_review'].includes(action)) {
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
      event?.action === 'preflight_review' ? 'Excluido en el cotejo' :
      event?.action === 'execution_error' ? 'Requiere revisión' : 'Pendiente de verificar';
    if (partialLoad) partial++;
    else if (!verified) pending++;
    else if (item.existing) existing++;
    else loaded++;
    const row = body.insertRow();
    row.className = verified ? 'cash-result-verified' : 'cash-result-pending';
    const invoices = Array.isArray(item.invoices) ? item.invoices.map(invoice => invoice.invoice).join(', ') : '';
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

function watchCashTask() {
  if (taskTimer !== undefined || (!executing && !auditing && !cashTask)) return;
  taskTimer = setTimeout(async () => {
    const previous = cashTask;
    try {
      ({task: cashTask} = await request('task', {}));
      updateZetaButtons();
      if (previous && !cashTask && !executing && !auditing && !cancelling) await refresh();
    } catch (error) {
      if (cashTask || executing || auditing) batchStatus.textContent = 'No se pudo consultar el proceso. ' + error.message;
    } finally {
      taskTimer = undefined;
      watchCashTask();
    }
  }, 400);
}

cancelButton.addEventListener('click', async () => {
  if (!cashTask || cancelling) return;
  cancelling = true;
  updateZetaButtons();
  statusMessage.textContent = 'Deteniendo el proceso de Caja y bancos…';
  try {
    const result = await request('cancel', {id: cashTask.id});
    statusMessage.textContent = result.cancelled
      ? 'Proceso cancelado. Revisá los resultados de las operaciones que habían empezado.'
      : 'El proceso ya terminó.';
    batchStatus.textContent = statusMessage.textContent;
    await refresh();
  } catch (error) {
    statusMessage.textContent = 'No se pudo confirmar la cancelación. ' + error.message;
  } finally {
    cancelling = false;
    updateZetaButtons();
    watchCashTask();
    if (data) renderFees();
  }
});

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
    if (movement.colors?.length) return 'marked';
    if (movement.review.skipped) return 'pending';
    if (action === 'execution_error' || action === 'preflight_review') return 'review';
    return movement.review.plan ? 'approved' : 'pending';
  };
  const candidates = data.movements.filter(movement => {
    const status = statusOf(movement);
    const showStatus = planStatus.value === 'all' || status === planStatus.value ||
      (planStatus.value === 'pending' && status === 'review');
    return showStatus && isPayment(movement) && matchesColor(movement, planColor.value);
  });
  const priority = movement => {
    const status = statusOf(movement);
    if (status === 'processed' || status === 'marked') return 2;
    return (status === 'review' ? 'pending' : status) === planOrder.value ? 0 : 1;
  };
  const sourceOrder = (left, right) => left.sheet.localeCompare(right.sheet, 'es') || left.row - right.row;
  candidates.sort((left, right) => planOrder.value === 'original' ? sourceOrder(left, right) :
    priority(left) - priority(right) || right.date.localeCompare(left.date) || sourceOrder(left, right));
  const updateCount = () => {
    document.querySelector('#plan-count').textContent = candidates.length + ' visibles · ' +
      candidates.filter(item => !item.review.plan && !item.review.skipped && statusOf(item) === 'pending').length +
      ' por aprobar · ' + approvedIds().length + ' listos para cotejar · ' +
      candidates.filter(item => item.review.skipped).length + ' salteados';
  };
  updateCount();
  if (!candidates.length) emptyTable(body, 7, data.has_workbook
    ? 'No hay pagos o egresos con estos filtros. Probá Todos o revisá Comisiones.' : 'Importá la planilla de Caja e Itaú.');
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
    const needsReview = ['execution_error', 'preflight_review', 'recorded_review'].includes(event?.action);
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
      row.dataset.state = movement.colors?.length || skipped ? 'skipped' : needsReview ? 'review' :
        unchanged || terminal ? 'approved' : 'pending';
      state.textContent = terminal ? (event.action === 'verified' ? 'Verificado' : 'Cargado · revisar') :
        movement.colors?.length ? 'Marcado en el Excel · excluido de la carga' :
          skipped ? 'Pendiente · salteado' : needsReview ? 'Requiere revisión' : unchanged ? 'Aprobado' : 'Pendiente';
      approve.textContent = 'Confirmar';
      approve.hidden = Boolean(unchanged) || Boolean(skipped) || terminal || movement.colors?.length;
      approve.disabled = executing ||
        data.execution.some(event => event.movement_id === movement.id && !['execution_error', 'preflight_review'].includes(event.action)) ||
        !code || !amount.value || !amount.validity.valid;
      skip.textContent = skipped ? 'Volver a incluir' : 'Saltear';
      skip.hidden = terminal || movement.colors?.length;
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
      if (zetaBusy()) return;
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
      if (zetaBusy()) return;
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
        updateCount();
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
  if (!data || !allMovements.open) return;
  const fragment = document.createDocumentFragment();
  const completed = completedIds();
  const visible = data.movements.filter(movement => !movement.fee_group &&
    (!filter.value || (movement.review.group || movement.group) === filter.value) &&
    matchesColor(movement, allColor.value));
  for (const movement of visible) {
    const group = movement.review.group || movement.group;
    const row = fragment.appendChild(document.createElement('tr'));
    row.insertCell().textContent = movement.date;
    row.insertCell().textContent = movement.sheet + ' · fila ' + movement.row;
    const concept = row.insertCell();
    concept.textContent = movement.concept;
    concept.title = movement.filename + ' · fila ' + movement.row;
    const sign = movement.direction === 'out' ? '−' : '+';
    row.insertCell().textContent = sign + movement.amount + ' ' + movement.currency;
    row.insertCell().textContent = movement.colors?.length ? 'Marcado en el Excel' :
      completed.has(movement.id) ? 'Procesado' :
      group === 'income' || group === 'transfer' ? 'Fuera del lote de egresos' :
      movement.review.skipped ? 'Salteado' : 'Sin marca';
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
      if (zetaBusy()) return;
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
  document.querySelector('#cash-all-count').textContent = visible.length + ' movimientos visibles.';
  if (!visible.length) emptyTable(rows, 6, 'No hay movimientos con estos filtros.');
}

function renderFees() {
  const fees = document.querySelector('#bank-fee-rows');
  fees.replaceChildren();
  const pending = new Set(pendingFeeIds());
  const allFees = data.movements.filter(isFee);
  document.querySelector('#cash-fee-count').textContent = allFees.length + ' en la planilla · ' +
    allFees.filter(fee => fee.colors?.length).length + ' marcadas · ' +
    pending.size + ' para cotejar y cargar si faltan en Zeta.';
  const visible = allFees.filter(fee => feeFilter.value === 'all' || pending.has(fee.id));
  visible.sort((left, right) => Number(pending.has(right.id)) - Number(pending.has(left.id)) ||
    right.date.localeCompare(left.date) || left.sheet.localeCompare(right.sheet) || left.row - right.row);
  if (!visible.length) emptyTable(fees, 5, data.has_workbook
    ? 'No hay comisiones con este filtro.' : 'Importá la planilla para ver las comisiones.');
  const covered = new Set(data.covered_fee_rows || []);
  const feeEvents = new Map(data.execution.map(event => [event.movement_id, event]));
  for (const fee of visible) {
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
      ['recorded_review', 'execution_error', 'preflight_review'].includes(event?.action) ? 'Requiere revisión' :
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
}

async function refresh() {
  data = await request('list', {});
  cashTask = data.task;
  watchCashTask();
  updateWorkbookSummary();
  const selection = filter.value;
  filter.replaceChildren(new Option('Todos', ''));
  for (const [value, label] of Object.entries(data.groups)) filter.add(new Option(label, value));
  filter.value = Object.hasOwn(data.groups, selection) ? selection : '';
  setCatalogOptions(suppliers, data.suppliers);
  setCatalogOptions(concepts, data.concepts);
  renderPlan();
  renderFees();
  render();
  renderResults();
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
  if (!window.confirm('Cotejar ' + description + ' con Zeta y cargar solo los faltantes. ¿Continuar?')) return;
  lastBatch = {ids: batchIds, start: data.execution.length};
  resultScope.querySelector('option[value="batch"]').disabled = false;
  resultScope.value = 'batch';
  executing = true;
  updateZetaButtons();
  watchCashTask();
  statusMessage.textContent = 'Cotejando la última planilla con Zeta antes de cargar…';
  batchStatus.textContent = statusMessage.textContent;
  try {
    const result = await request('execute', {ids, fee_ids: feeIds, workbook_id: data.workbook_id});
    statusMessage.textContent = result.cancelled
      ? 'Lote cancelado. Revisá los resultados de las operaciones que habían empezado.'
      : result.error ? 'Lote detenido · ' + result.error :
      'Lote terminado · ' + result.loaded + ' cargados · ' +
      result.preflight_excluded + ' excluidos en el cotejo · ' + result.requires_review + ' para revisar.';
    if (result.preflight_excluded) {
      statusMessage.textContent += ' El motivo de cada exclusión figura en Resultados de carga.';
    }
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
  for (const item of auditRows) {
    if (auditFilter.value === 'issues' && item.status === 'Bien') continue;
    if (!['all', 'issues'].includes(auditFilter.value) && auditFilter.value !== item.status) continue;
    const row = body.insertRow();
    for (const value of [item.status, item.date + ' · ' + item.source, item.name, item.account,
      item.amount + ' ' + item.currency, item.documents.join(', '), item.detail]) {
      row.insertCell().textContent = value;
    }
  }
}

function showAudit(result) {
  auditRows = result.rows;
  const counts = new Map();
  for (const item of auditRows) counts.set(item.status, (counts.get(item.status) || 0) + 1);
  const summary = ['Bien', 'Mal cargado', 'Faltante', 'Posible duplicado', 'Revisar']
    .map(label => label + ' ' + (counts.get(label) || 0)).join(' · ');
  auditStatus.textContent = result.start + ' a ' + result.end + ' · ' + summary;
  document.querySelector('#cash-audit-report').hidden = false;
  auditFilter.value = 'issues';
}

auditFilter.addEventListener('change', renderAuditRows);
auditButton.addEventListener('click', async () => {
  if (zetaBusy()) return;
  auditing = true;
  updateZetaButtons();
  watchCashTask();
  const report = document.querySelector('#cash-audit-report');
  report.hidden = true;
  auditStatus.textContent = 'Descargando recibos, caja y banco de Zeta y verificando los movimientos…';
  try {
    const result = await request('audit', {});
    if (result.cancelled) {
      auditStatus.textContent = 'Conciliación cancelada.';
      return;
    }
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
    watchCashTask();
  }
});

filter.addEventListener('change', render);
allColor.addEventListener('change', render);
allMovements.addEventListener('toggle', render);
document.querySelector('#cash-all-link').addEventListener('click', () => { allMovements.open = true; });
feeFilter.addEventListener('change', () => { if (data) renderFees(); });
importButton.addEventListener('click', () => file.click());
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
  if (!selected || !token || zetaBusy()) return;
  importing = true;
  updateZetaButtons();
  statusMessage.textContent = 'Importando ' + selected.name + '…';
  let imported = false;
  try {
    const content = await readFileContent(selected);
    const result = await request('import', {filename: selected.name, content});
    imported = true;
    lastBatch = null;
    resultScope.querySelector('option[value="batch"]').disabled = true;
    resultScope.value = 'current';
    planColor.value = 'unmarked';
    planStatus.value = 'all';
    planOrder.value = 'pending';
    feeFilter.value = 'all';
    filter.value = '';
    allColor.value = 'all';
    data = null;
    workbookStatus.textContent = 'Archivo guardado: ' + selected.name;
    await refresh();
    const count = result.inserted + result.duplicates;
    statusMessage.textContent = 'Excel importado. ' + count + ' movimientos leídos y marcas actualizadas.';
  } catch (error) {
    statusMessage.textContent = imported
      ? 'El Excel se guardó, pero no se pudo actualizar la vista. ' + error.message
      : 'No se importó el Excel. ' + (error.message || 'No se pudo leer el archivo.');
  } finally {
    file.value = '';
    importing = false;
    updateZetaButtons();
    if (data) renderFees();
  }
});

fetch('/api/cash/session').then(async response => {
  if (!response.ok) throw new Error('No se pudo iniciar el módulo de Caja y bancos.');
  const session = await response.json();
  token = session.token;
  return refresh();
}).catch(error => {
  workbookStatus.textContent = 'No se pudo consultar el Excel activo.';
  statusMessage.textContent = error.message;
  updateZetaButtons();
});
