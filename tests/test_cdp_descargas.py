"""Reproduce el tráfico de una sesión browser a través del puente, sin sockets."""
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/backend'))
import cdp_transport as cdp


class ImmediateRelayThread:
    def __init__(self,target,**kwargs):self.target=target
    def start(self):
        if getattr(self.target,'__name__','')=='from_chrome':self.target()


class BrowserDownloadBridgeTests(unittest.TestCase):
    def test_browser_command_response_reaches_playwright_while_other_tabs_stay_hidden(self):
        captured={};server=MagicMock();server.server_port=12345
        def make_server(address,handler):captured['handler']=handler;return server
        upstream=MagicMock();downstream=MagicMock()
        browser_event={'method':'Target.attachedToTarget','params':{'sessionId':'browser-session','targetInfo':{'type':'browser','targetId':'browser-root'}}}
        browser_response={'id':77,'sessionId':'browser-session','result':{}}
        other_event={'method':'Target.attachedToTarget','params':{'sessionId':'other-session','targetInfo':{'type':'page','targetId':'other-tab'}}}
        page_event={'method':'Target.attachedToTarget','params':{'sessionId':'zeta-session','targetInfo':{'type':'page','targetId':'zeta-tab'}}}
        upstream.receive.side_effect=[browser_event,browser_response,other_event,page_event,OSError('end')]
        downstream.receive.side_effect=OSError('end')
        with patch.object(cdp,'ThreadingHTTPServer',side_effect=make_server),patch.object(cdp.threading,'Thread',ImmediateRelayThread),patch.object(cdp,'WebSocket',return_value=downstream):
            bridge=cdp.ScopedCDP('ws://127.0.0.1:9223/devtools/browser/root','zeta-tab',initial_websocket=upstream)
            handler=object.__new__(captured['handler'])
            handler.path=bridge.path
            handler.headers={'Sec-WebSocket-Key':'dGhlIHNhbXBsZSBub25jZQ==','Upgrade':'websocket'}
            handler.connection=MagicMock()
            for method in ['send_response','send_header','end_headers']:setattr(handler,method,MagicMock())
            handler.do_GET()
        forwarded=[call.args[0] for call in downstream.send_json.call_args_list]
        self.assertIn(browser_event,forwarded)
        self.assertIn(browser_response,forwarded)
        self.assertIn(page_event,forwarded)
        self.assertNotIn(other_event,forwarded)
        detached=[call.args[0]['params']['sessionId'] for call in upstream.send_json.call_args_list if call.args[0].get('method')=='Target.detachFromTarget']
        self.assertEqual(detached,['other-session'])


if __name__=='__main__':unittest.main()
