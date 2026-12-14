"""Sobres bancarios sin Receptor: contexto, deduplicación y empresa destino."""
import io
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/backend'))
from xml_source import SourceError, parse_xml, read_xml_documents, read_zip_documents
from workspace_store import Store
from test_workflow import xml, COMPANY, SUPPLIER


def cfe(number=1):
    return xml(number).replace(f'<Receptor><DocRecep>{COMPANY}</DocRecep></Receptor>'.encode(), b'')


def envelope(*documents, recipient=COMPANY, emitter=SUPPLIER):
    return (f'<EnvioCFE_entreEmpresas xmlns="http://cfe.dgi.gub.uy"><Caratula>'
            f'<RutReceptor>{recipient}</RutReceptor><RUCEmisor>{emitter}</RUCEmisor>'
            '</Caratula>'.encode() + b''.join(b'<CFE_Adenda>' + doc + b'</CFE_Adenda>' for doc in documents)
            + b'</EnvioCFE_entreEmpresas>')


class EnvelopeRecipientTests(unittest.TestCase):
    def test_multiple_cfes_keep_original_nodes_and_recipient(self):
        records = read_xml_documents(envelope(cfe(1), cfe(2)), 'bank.xml')
        self.assertEqual([s['numero'] for _, s in records], ['1', '2'])
        for raw, source in records:
            self.assertEqual(source['receptor'], COMPANY)
            self.assertEqual(source['receptorOrigen'], 'caratula')
            self.assertEqual(source['dirRecep'], '')
            self.assertNotIn(b'<Receptor>', raw)
            self.assertEqual(source['archivoXMLOriginal'], 'bank.xml')

    def test_single_cfe_and_direct_parser(self):
        document = envelope(cfe())
        self.assertEqual(parse_xml(document)['receptor'], COMPANY)
        self.assertEqual(read_xml_documents(document)[0][1]['receptor'], COMPANY)

    def test_header_recipient_is_preserved(self):
        source = read_xml_documents(envelope(xml(), recipient='000000000003'))[0][1]
        self.assertEqual(source['receptor'], COMPANY)
        self.assertEqual(source['receptorOrigen'], 'cfe')

    def test_no_cover_or_invalid_recipient_remains_rejected(self):
        for document in (cfe(), envelope(cfe(), recipient=''), envelope(cfe(), recipient='123'),
                         b'<EnvioCFE_entreEmpresas>' + cfe() + b'</EnvioCFE_entreEmpresas>'):
            with self.subTest(document=document), self.assertRaises(SourceError):
                read_xml_documents(document)

    def test_duplicate_receiver_and_incomplete_receiver_are_rejected(self):
        for receiver in (b'<Receptor/><Receptor/>', b'<Receptor/>'):
            document = cfe().replace(b'</Emisor>', b'</Emisor>' + receiver)
            with self.subTest(receiver=receiver), self.assertRaises(SourceError):
                read_xml_documents(envelope(document))

    def test_wrong_cover_emitter_is_rejected(self):
        with self.assertRaisesRegex(SourceError, 'emisor'):
            read_xml_documents(envelope(cfe(), emitter='000000000003'))

    def test_repeated_envelopes_are_deduplicated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bank.zip'
            with ZipFile(path, 'w') as archive:
                for index in range(3):
                    archive.writestr(f'bank{index}.xml', envelope(cfe(1), cfe(2), cfe(3)))
            records = read_zip_documents(path)
            self.assertEqual(len(records), 3)

    def test_store_checks_company_and_reimport_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            store.configure({'rut': COMPANY, 'name': 'Prueba', 'tolerance': '1.00'})
            store.import_documents('bank.xml', envelope(cfe(1), cfe(2)))
            store.import_documents('bank.xml', envelope(cfe(1), cfe(2)))
            self.assertEqual(len(Store(Path(directory)).invoices()), 2)
            with self.assertRaisesRegex(ValueError, 'receptor'):
                store.import_documents('other.xml', envelope(cfe(3), recipient='000000000003'))
            self.assertEqual(len(store.invoices()), 2)


if __name__ == '__main__':
    unittest.main()
