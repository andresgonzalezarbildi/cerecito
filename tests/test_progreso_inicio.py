"""La preparación informa su fase sin crear resultados de facturas ficticios."""
from pathlib import Path
import json
import sys
import tempfile
import threading
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/backend'))
from workspace_store import Store,now
from workspace_jobs import Jobs


class StartupProgressTests(unittest.TestCase):
    def test_phase_updates_do_not_count_as_invoices(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory));store.configure({'rut':'000000000001','name':'Prueba','tolerance':'1'})
            with store.connect() as db:
                db.execute('INSERT INTO jobs VALUES(?,?,?,?,?)',('startup',store.company(),'queued',json.dumps({'total':40,'done':0,'items':[],'precheck':True}),now()))
            def runner(payload,save,progress,cancelled):
                progress({'fase':'preparacion','mensaje':'Esperando el Excel…'})
                with store.connect() as db:
                    data=json.loads(db.execute('SELECT data FROM jobs WHERE id=?',('startup',)).fetchone()['data'])
                    self.assertEqual(data['done'],0)
                    self.assertEqual(data['items'],[])
                    self.assertEqual(data['message'],'Esperando el Excel…')
                    self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0],0)
                progress({'clave':'invoice-key','estado':'AUSENTE_VERIFICADO'})
                return 0
            Jobs(store,runner=runner).work('startup',{'identities':{}},False,threading.Event())
            with store.connect() as db:
                row=db.execute('SELECT status,data FROM jobs WHERE id=?',('startup',)).fetchone()
                self.assertEqual(row['status'],'finished')
                self.assertEqual(json.loads(row['data'])['done'],1)
                self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0],1)


if __name__=='__main__':unittest.main()
