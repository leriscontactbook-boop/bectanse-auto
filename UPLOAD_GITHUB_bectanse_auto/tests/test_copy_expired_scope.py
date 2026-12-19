"""Offline policy checks. No MT5 sessions or broker calls."""
import json,time,unittest
from copy_trading.preflight_transport import _preserves_scope

def package(symbols):
    proof=dict(member_code='m',account_id=1,master={'login':'master'},target_review={'identity':{'login':'target'}},configuration_digest='config',matrix={'artifact':'matrix'})
    records=[dict(scope={'source_symbol':k,'target_symbol':v},restrictions={'max_volume':0.02}) for k,v in symbols.items()]
    return dict(evidence_id='id',files={'id.json':json.dumps(proof),'matrix':json.dumps(dict(records=records))}),proof

class TestScope(unittest.TestCase):
    def setUp(self):
        self.old=package({'BTC':'BTC!','EUR':'EUR!'})[0]
        self.pending=0
        self.rows=[[dict(source='MT5_TERMINAL',positions=[],observed_at=time.time(),expires_at=time.time()+20)]]
        self.new,self.proof=package({'BTC':'BTC!'})
    def run_query(self,sql,**kw):
        if 'SELECT bundle' in sql:return [[self.old]]
        if 'COUNT(*)' in sql:return [[self.pending]]
        self.assertIn('r.expires_at<=clock_timestamp()',sql)
        return self.rows
    def check(self):
        from types import SimpleNamespace
        return _preserves_scope(SimpleNamespace(run=self.run_query),'m','prior',self.new,self.proof)
    def test_subset(self):
        self.assertTrue(self.check())
        self.rows=[]
        self.assertFalse(self.check())
    def test_pending(self):
        self.pending=1
        self.assertFalse(self.check())
    def test_exposure(self):
        for value in ([{'ticket':7}],None):
            self.rows[0][0]['positions']=value
            self.assertFalse(self.check())
    def test_stale(self):
        self.rows[0][0]['observed_at']-=40
        self.assertFalse(self.check())
    def test_wrong_account(self):
        self.proof['account_id']=2
        self.assertFalse(self.check())
    def test_no_reassignment(self):
        for values in ({'BTC':'OTHER'},{},{'GBP':'GBP!'}):
            self.new,self.proof=package(values)
            self.assertFalse(self.check())
    def test_limit(self):
        self.new['files']['matrix']=self.new['files']['matrix'].replace('0.02','0.03')
        self.assertFalse(self.check())
if __name__=='__main__':unittest.main()
