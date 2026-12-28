from scripts.axiom_growth import model
from scripts.axiom_growth.writer_seed import inventory


def test_seed_disallows_hashes_without_input_evidence_even_if_totals_match():
    anon, key, attempt = 'a' * 64, 'b' * 64, 'c' * 64
    journey = model.digest('journey:' + anon)
    hit = model.digest('gateway-attempt-snapshot:' + attempt)
    state = {'events': [{'event': 'acquisition.signup_completed', 'event_id': key, 'anonymous_fingerprint': anon}],
             'daily': [], 'gateway_audits': [{'attempt_id': attempt}], 'hashes': dict.fromkeys([key, journey, hit])}
    assert inventory(state)['seed_ids_covered']
    state['gateway_audits'] = []
    result = inventory(state)
    assert result['outputs_without_retained_inputs'] == 1 and not result['seed_ids_covered']
    state['hashes'].pop(key)
    state['hashes']['d' * 64] = None
    assert inventory(state)['inputs_without_oracle_output'] == 1
    assert inventory(state)['outputs_without_retained_inputs'] == 2
    assert not inventory(state)['full_writer_parity']
