from copy_trading import guardian

def test_inventory_ambiguity_and_missing_worker(monkeypatch):
    from copy_trading import access
    monkeypatch.setattr(access,'copy_access',lambda m:(True,0))
    key='a'*64
    class Registry:
        def run(self,query,**args):
            assert query.strip().startswith('SELECT')
            return [(key,7,{'actif':True},'ACTIVE',False,True,False)]
    def check(rows):
        return [v['state'] for v in guardian.reconcile_terminals(Registry(),{'bindings':rows})]
    assert check([[key,40,0,0]])==['OWNER_REVIEW']
    assert check([[key,40,9,2]])==['BOUND']
    assert check([[key,40,9,2],[key,41,0,0]])==['DUPLICATE_REVIEW']*2
    assert check([['b'*64,40,0,0]])==['IDENTITY_UNKNOWN']
    assert check([[key,40,9,0]])==[]
    assert check([[key,40,0,0]]*65)==[]
