from unittest.mock import Mock
import pytest
from copy_trading import native_confirmation as n

@pytest.mark.parametrize('change,decision,access,expected',[
 ({},'APPROVED',True,True),({},None,True,True),({},'PAUSED',True,False),
 ({},'REFUSED',True,False),({},None,False,False),({'version':3},None,True,False),
 ({'server':'other'},None,True,False),({'account_id':1},None,True,False),
 ({'member_code':'other'},None,True,False),({'login':'2'},None,True,False)])
def test_authentication_only(monkeypatch,change,decision,access,expected):
    conn=Mock()
    config=dict(login='123',server='broker')
    identity=dict(config,member_code='m',account_id=2,version=4)
    conn.run.return_value=[[{},4,decision,{**identity,**change}]]
    monkeypatch.setattr(n,'copy_access',lambda m:(access,None))
    assert n.confirmed(conn,'m',2,4,config,False) is expected
    assert conn.run.call_count==1 and conn.run.call_args.args[0].startswith('SELECT')
