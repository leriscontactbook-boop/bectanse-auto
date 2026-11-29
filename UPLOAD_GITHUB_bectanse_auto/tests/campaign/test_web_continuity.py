"""Check the proxy transport and the deployment separation without live writes."""
import json,os,sys,unittest
from pathlib import Path
from unittest.mock import patch
from flask import Flask
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from media_proxy import remote_media

class Upstream:
    status_code=206
    headers={'Content-Type':'video/mp4','Content-Length':'3','Content-Range':'bytes 0-2/9','Connection':'close','Set-Cookie':'untrusted=x'}
    closed=False
    def iter_content(self,size):yield b'abc'
    def close(self):self.closed=True

class Continuity(unittest.TestCase):
    def test_media_stream_preserves_range_without_hop_headers(self):
        app=Flask(__name__);up=Upstream()
        with patch.dict(os.environ,{'BECTANSE_MEDIA_ORIGIN':'http://runtime.railway.internal:8080'}):
            with app.test_request_context('/offre-decouverte/assets/media/academie.mp4',headers={'Range':'bytes=0-2','Cookie':'session=signed'}):
                with patch('media_proxy.requests.request',return_value=up) as request:
                    r=remote_media();self.assertEqual(r.status_code,206)
                    self.assertEqual(r.get_data(),b'abc');self.assertTrue(up.closed)
                    self.assertEqual(r.headers['Content-Range'],'bytes 0-2/9')
                    self.assertNotIn('Set-Cookie',r.headers)
                    self.assertEqual(request.call_args.kwargs['headers']['Range'],'bytes=0-2')
    def test_runtime_uses_local_media(self):
        with patch.dict(os.environ,{'BECTANSE_MEDIA_ORIGIN':''}):self.assertIsNone(remote_media())
    def test_web_has_no_background_scheduler(self):
        root=Path(__file__).resolve().parents[2]
        source=(root/'web_entry.py').read_text()
        self.assertIn("os.environ['BECTANSE_SKIP_STARTUP']='1'",source)
        c=json.loads((root/'railway.json').read_text())['deploy']
        self.assertEqual('python deployment_start.py',c['startCommand'])
        self.assertIn("'web':'web_entry:app'",(root/'deployment_start.py').read_text())
        self.assertGreaterEqual(c['overlapSeconds'],30)
        self.assertGreaterEqual(c['drainingSeconds'],180)
        self.assertEqual(c['healthcheckPath'],'/health')
        self.assertNotIn('campaign_release',c['startCommand'])
if __name__=='__main__':unittest.main()
