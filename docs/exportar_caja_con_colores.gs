// Reemplazá solo exportarCajaRango. Conservá onOpen y el menú de importación.
function exportarCajaRango() {
  const ui = SpreadsheetApp.getUi();
  const inicio = ui.prompt('Exportar caja', 'Desde (MM/AAAA):', ui.ButtonSet.OK_CANCEL);
  if (inicio.getSelectedButton() !== ui.Button.OK) return;
  const fin = ui.prompt('Exportar caja', 'Hasta (MM/AAAA), inclusive:', ui.ButtonSet.OK_CANCEL);
  if (fin.getSelectedButton() !== ui.Button.OK) return;

  function mes(valor) {
    const partes = valor.trim().match(/^(0?[1-9]|1[0-2])\/(\d{4})$/);
    if (!partes) throw new Error('Usá MM/AAAA, por ejemplo 07/2026.');
    return Number(partes[2]) * 12 + Number(partes[1]) - 1;
  }

  try {
    const desde = mes(inicio.getResponseText());
    const hasta = mes(fin.getResponseText());
    if (desde > hasta) throw new Error('El mes inicial es posterior al final.');
    const origen = SpreadsheetApp.getActiveSpreadsheet();
    const zona = origen.getSpreadsheetTimeZone();
    const hojas = [
      ['Caja $', 'Caja $', 3],
      ['Caja U$S', 'Caja U$S', 3],
      ['Itau $', 'Banco Relitto $', 2],
      ['Itau U$S', 'Banco Relitto USD', 2],
    ].map(([nombre, alternativo, encabezados]) => {
      const hoja = origen.getSheetByName(nombre) || origen.getSheetByName(alternativo);
      if (!hoja) throw new Error('No se encontró la hoja ' + nombre);
      return {nombre, hoja, encabezados};
    });
    const titulo = 'Caja ' + inicio.getResponseText() + ' a ' + fin.getResponseText();
    const destino = SpreadsheetApp.create(titulo);
    destino.setSpreadsheetTimeZone(zona);
    destino.setSpreadsheetLocale(origen.getSpreadsheetLocale());
    const vacia = destino.getSheets()[0];

    for (const {nombre, hoja, encabezados} of hojas) {
      const rango = hoja.getDataRange();
      const valores = rango.getValues();
      const fondos = rango.getBackgrounds();
      const letras = rango.getFontColors();
      const formatos = rango.getNumberFormats();
      const indices = [];
      for (let i = 0; i < valores.length; i++) {
        const fecha = valores[i][0];
        if (i < encabezados) {
          indices.push(i);
          continue;
        }
        if (!(fecha instanceof Date) || isNaN(fecha.getTime())) continue;
        const periodo = mes(Utilities.formatDate(fecha, zona, 'MM/yyyy'));
        if (periodo >= desde && periodo <= hasta) indices.push(i);
      }
      const nueva = destino.insertSheet(nombre);
      const ancho = rango.getNumColumns();
      if (indices.length > nueva.getMaxRows()) {
        nueva.insertRowsAfter(nueva.getMaxRows(), indices.length - nueva.getMaxRows());
      }
      if (ancho > nueva.getMaxColumns()) {
        nueva.insertColumnsAfter(nueva.getMaxColumns(), ancho - nueva.getMaxColumns());
      }
      const salida = nueva.getRange(1, 1, indices.length, ancho);
      salida.setValues(indices.map(i => valores[i].map(
        valor => typeof valor === 'string' && valor.startsWith('=') ? "'" + valor : valor
      )));
      salida.setBackgrounds(indices.map(i => fondos[i]));
      salida.setFontColors(indices.map(i => letras[i]));
      salida.setNumberFormats(indices.map(i => formatos[i]));
      nueva.setFrozenRows(encabezados);
      nueva.getRange(1, 1, encabezados, ancho).setFontWeight('bold');
      nueva.autoResizeColumns(1, Math.min(ancho, 12));
    }
    destino.deleteSheet(vacia);
    SpreadsheetApp.flush();
    const url = 'https://docs.google.com/spreadsheets/d/' + destino.getId() + '/export?format=xlsx';
    const html = HtmlService.createHtmlOutput(
      '<p><a href="' + url + '" target="_blank">Descargar Excel</a></p>' +
      '<p><a href="' + destino.getUrl() + '" target="_blank">Abrir en Google Sheets</a></p>'
    ).setWidth(390).setHeight(160);
    ui.showModalDialog(html, 'Exportación terminada');
  } catch (error) {
    ui.alert('No se pudo exportar: ' + error.message);
  }
}
