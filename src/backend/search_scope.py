"""Búsquedas desde junio de 2026, con un máximo de 365 días por consulta."""

from runtime_paths import DATA_DIR, CODE_DIR, APP_DIR, APP_URL, company_rut, control_value, category_provider_rut
import json
from datetime import date, timedelta
from pathlib import Path

ALLOWED_YEARS = (2025, 2026, 2027)
SEARCH_START = date(2026, 6, 1)


def search_window(today=None):
    today=today or date.today()
    return max(SEARCH_START,today-timedelta(days=364)),today


def search_period(today=None):
    return tuple(day.strftime('%d/%m/%y') for day in search_window(today))


def limit_search_period(start,end):
    def parse(value):
        from datetime import datetime
        return date.fromisoformat(value) if '-' in value else datetime.strptime(value,'%d/%m/%y').date()
    end=parse(end)
    start=max(parse(start),SEARCH_START,end-timedelta(days=364))
    if end<start:raise ValueError('No se buscan facturas anteriores al 01/06/2026.')
    return start.strftime('%d/%m/%y'),end.strftime('%d/%m/%y')


def search_years(include_future=True):
    config=json.loads((DATA_DIR/'configuracion_zeta.json').read_text(encoding='utf-8'))
    years=config.get('anios_busqueda_duplicados',list(ALLOWED_YEARS))
    if not isinstance(years,list) or not years or any(type(y) is not int or y not in ALLOWED_YEARS for y in years):
        raise ValueError('La búsqueda solo permite años 2025, 2026 y 2027.')
    return sorted(set(y for y in years if include_future or y<=date.today().year))


def invoice_search_period(issued, *, today=None):
    """Solo comprobantes desde junio de 2026 y consultas de hasta un año."""
    today = today or date.today()
    issued = date.fromisoformat(issued)
    if issued > today:
        raise ValueError('Fecha futura: no se demuestra ausencia.')
    if issued < search_window(today)[0]:
        raise ValueError('Factura fuera del período de búsqueda: no se consulta antes del 01/06/2026 ni más de un año.')
    if issued.year not in search_years():
        raise ValueError('Año de factura fuera de las búsquedas configuradas: revisar su histórico.')
    return search_period(today)
