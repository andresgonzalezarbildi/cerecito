"""Restauración selectiva y actualización por cambios puntuales, sin sustituir la aplicación."""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile

HERE=Path(__file__).resolve().parent
DATA=json.loads((HERE/'parche_facturas.json').read_text(encoding='utf-8'))
HASHES=DATA['hashes']
PATCHES=DATA['patches']

def digest(raw):
    return hashlib.sha256(raw).hexdigest()

def released(rel,raw):
    return digest(raw) in HASHES.get(rel,[])

def backup_changes(root,folder):
    """Only custom versions overwritten by our cumulative packages, never data."""
    result={}
    for rel in HASHES:
        before=folder/rel
        if before.is_file():
            raw=before.read_bytes()
            if not released(rel,raw):
                result[rel]=raw
    return result

def patch_file(rel,raw):
    bom=raw.startswith(b'\xef\xbb\xbf')
    text=raw.decode('utf-8-sig')
    newline='\r\n' if '\r\n' in text else '\n'
    text=text.replace('\r\n','\n')
    for num,hunk in enumerate(PATCHES[rel],1):
        old,new=hunk['old'],hunk['new']
        # Check the complete context, not a potentially repeated single line.
        if text.count(new)==1:
            continue
        if text.count(old)!=1:
            raise ValueError(f'{rel}: cambio {num} no coincide con el código local. No se modificaron archivos.')
        text=text.replace(old,new,1)
    if rel.endswith('.py'):
        compile(text,rel,'exec')
    return (b'\xef\xbb\xbf' if bom else b'')+text.replace('\n',newline).encode('utf-8')

def plan(root,folder=None):
    pending={}
    recovered=[]
    if folder:
        for rel,raw in backup_changes(root,folder).items():
            live=root/rel
            if not live.is_file():
                raise ValueError(f'Falta {rel}. No se restaurará automáticamente.')
            current=live.read_bytes()
            if current==raw:
                continue
            if not released(rel,current):
                raise ValueError(f'{rel} tiene otros cambios locales posteriores. No se sobrescribirá. Enviar este respaldo y el código actual para fusionarlos.')
            pending[rel]=raw
            recovered.append(rel)
    for rel in PATCHES:
        live=root/rel
        if not live.is_file():
            raise ValueError(f'Falta {rel}. No se aplicará un parche incompleto.')
        original=pending.get(rel,live.read_bytes())
        pending[rel]=patch_file(rel,original)
    changes={rel:raw for rel,raw in pending.items() if (root/rel).read_bytes()!=raw}
    for rel,raw in changes.items():
        if rel.endswith('.py'):
            compile(raw.decode('utf-8-sig'),rel,'exec')
    return changes,recovered

def choose_backup(root):
    parent=root/'RESPALDO_ANTES_DE_ACTUALIZAR'
    folders=sorted((p for p in parent.iterdir() if p.is_dir()),reverse=True) if parent.exists() else []
    candidates=[]
    for folder in folders:
        custom=backup_changes(root,folder)
        if not custom:
            continue
        ui=[p for p in custom if p.startswith('src/web/')]
        possible=any(re.search(rb'caja.{0,50}banco|banco.{0,50}caja|cash.?bank|bank.?cash|recibos.?de.?pago|payment.?movement|movimientos.?banc',v,re.I) for v in custom.values())
        candidates.append((folder,custom,ui,possible))
    if not candidates:
        print('No hay respaldos con código local diferente de las versiones acumulativas conocidas.')
        return None,False
    print('\nRespaldos con cambios locales:')
    print('Elegí aquel que se creó justo antes de perder Caja y Banco.')
    for i,(folder,custom,ui,possible) in enumerate(candidates,1):
        suffix=' | posibles referencias a Caja/Banco' if possible else ''
        print(f'  {i}. {folder.name} | {len(custom)} archivo(s), {len(ui)} de interfaz{suffix}')
    print('  0. Salir sin cambios')
    try:
        n=int(input('Número de respaldo: ').strip())
    except (ValueError,EOFError):
        return None,False
    if not 1<=n<=len(candidates):
        return None,False
    return candidates[n-1][0],True

def replace_file(path,raw):
    temp=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,prefix='.cerecito_parche_',delete=False) as f:
            temp=Path(f.name);f.write(raw)
        os.replace(temp,path)
    finally:
        if temp and temp.exists():
            temp.unlink()

def apply(root,changes,expected=None):
    # All modified files can be recovered even if the process fails.
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    backup=root/'RESPALDO_ANTES_DE_RECUPERAR'/stamp
    original={}
    if expected is not None and any((root/rel).read_bytes()!=raw for rel,raw in expected.items()):
        raise ValueError('El código cambió después de preparar el plan. No se modificó nada.')
    for rel in changes:
        path=root/rel
        original[rel]=path.read_bytes()
        target=backup/rel
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(path,target)
    # Check for edits since planning/backing up before changing anything.
    if any((root/rel).read_bytes()!=raw for rel,raw in original.items()):
        raise ValueError('El código cambió durante el respaldo. Cerrá los procesos y volvé a intentar.')
    done=[]
    try:
        for rel,raw in changes.items():
            replace_file(root/rel,raw);done.append(rel)
    except BaseException:
        for rel in reversed(done):
            replace_file(root/rel,original[rel])
        raise
    return backup

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',type=Path,default=HERE)
    parser.add_argument('--solo-parche',action='store_true')
    parser.add_argument('--respaldo')
    args=parser.parse_args()
    root=args.root.resolve()
    if not (root/'ABRIR_CERECITO.bat').is_file() or not (root/'src/backend/xml_source.py').is_file():
        raise ValueError('Extraé estos archivos en la carpeta principal de Cerecito (donde está ABRIR_CERECITO.bat).')
    port=int(os.environ.get('CERECITO_UI_PORT','8765'))
    try:
        with socket.create_connection(('127.0.0.1',port),timeout=.4):
            raise ValueError('Cerrá Cerecito antes de recuperar o actualizar.')
    except OSError:
        pass
    folder=None
    if args.respaldo:
        if Path(args.respaldo).name!=args.respaldo:
            raise ValueError('Indicá solamente el nombre de la carpeta de respaldo.')
        folder=root/'RESPALDO_ANTES_DE_ACTUALIZAR'/args.respaldo
        if not folder.is_dir():
            raise ValueError('El respaldo indicado no existe.')
    elif not args.solo_parche:
        if input('¿Recuperar Caja y Banco desde un respaldo? [S/n]: ').strip().casefold() not in {'n','no'}:
            folder,ok=choose_backup(root)
            if not ok:
                print('No se modificó nada. Si no encontrás el respaldo, consultá antes de continuar.')
                return 1
    changes,recovered=plan(root,folder)
    if folder:
        print('\nRespaldo seleccionado:',folder.name)
        print(f'Archivos locales a recuperar: {len(recovered)}')
        if not recovered:
            print('No se encontraron versiones locales nuevas para recuperar, o ya coinciden con el respaldo.')
    if not changes:
        print('No hay cambios pendientes; no se modificó nada.')
        return 0
    for rel in changes:
        print('  '+('RECUPERAR' if rel in recovered else 'PARCHE')+'  '+rel)
    print('\nNo se modifica la base de datos, configuraciones, facturas ni reglas.')
    expected={rel:(root/rel).read_bytes() for rel in changes}
    if input('¿Aplicar estos cambios? [s/N]: ').strip().casefold() not in {'s','si','sí'}:
        print('Cancelado sin cambios.')
        return 0
    backup=apply(root,changes,expected)
    print('\nLISTO. Se guardó respaldo de la versión actual en:',backup)
    print('Reabrí Cerecito y presioná Ctrl+F5. Comprobá que Caja y Banco aparezcan.')
    return 0

if __name__=='__main__':
    try:
        sys.exit(main())
    except Exception as e:
        print('\nERROR:',e)
        sys.exit(2)
