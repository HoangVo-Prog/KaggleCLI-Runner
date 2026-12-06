"""Small canonical reasoning packet; never include raw ledger or polling history."""
from .contracts import digest


def action_context(record, action):
    entry = next((x for x in record.get('entries',[]) if x['id']==action.get('experiment_id')), {})
    document = record.get('document',{})
    return {'contract_hash':digest(record), 'protocol':document.get('protocol',{}),
            'criteria':document.get('validation',{}).get('criteria',[]),
            'experiment':{k:entry[k] for k in ('id','science','environment','settings','notebook') if k in entry},
            'remote':action.get('remote'),'run_id':action.get('run_id'),'output_hash':action.get('output_hash')}
