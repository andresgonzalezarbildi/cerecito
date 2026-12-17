'use strict';

const form = document.querySelector('#zeta-control');
const input = document.querySelector('#zeta-zip');
const notice = document.querySelector('#notice');
const button = form.querySelector('button');

function readZip(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(',')[1]);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  const file = input.files[0];
  if (!file || button.disabled) return;
  input.disabled = button.disabled = true;
  notice.textContent = 'Generando el Excel de diferencias…';
  try {
    const stateResponse = await fetch('/api/state');
    const state = await stateResponse.json();
    if (!stateResponse.ok) throw new Error(state.error);
    const response = await fetch('/api/zeta/control', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Cerecito-Token': state.token},
      body: JSON.stringify({content: await readZip(file)}),
    });
    if (!response.ok) throw new Error((await response.json()).error);
    const filename = response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1];
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement('a');
    link.href = url;
    link.download = filename || 'Control-Zeta.xlsx';
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    notice.textContent = 'Excel listo. Abrí las hojas y expandí los grupos de errores con el signo +.';
  } catch (error) {
    notice.textContent = error.message;
  } finally {
    input.disabled = button.disabled = false;
  }
});
