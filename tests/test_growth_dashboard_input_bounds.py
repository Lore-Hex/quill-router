import pytest

from scripts.axiom_growth import dashboards as d


def test_every_live_chart_uses_budgeted_inputs(monkeypatch):
    calls = []

    def count(apl, *, end):
        calls.append((apl, end))
        return {'tables': [{'columns': [[d.INPUT_LIMIT - 1]]}]}

    monkeypatch.setattr(d, 'query', count)
    counts = d.validate_inputs(d.build(), 'fixed-end')
    assert len(counts) == len(calls) == len(d.RAW_INPUTS) + 1
    assert all(end == 'fixed-end' for _, end in calls)
    assert calls[-1][0] == d.EVENT_UNION + ' | summarize Rows=count()'
    for shard in d.EVENT_SHARDS:
        assert (shard + ' | summarize Rows=count()', 'fixed-end') in calls
        assert shard + d.EVENT_DEDUP in d.EVENT_UNION


@pytest.mark.parametrize('overflow', [*d.RAW_INPUTS.values(), d.EVENT_UNION])
def test_input_at_bound_refuses_publication(monkeypatch, overflow):
    def count(apl, *, end):
        n = d.INPUT_LIMIT if apl == overflow + ' | summarize Rows=count()' else 0
        return {'tables': [{'columns': [[n]]}]}

    monkeypatch.setattr(d, 'query', count)
    with pytest.raises(ValueError, match='Input bound failed'):
        d.validate_inputs(d.build(), 'fixed-end')


def test_extra_unbudgeted_union_leg_is_rejected_before_query():
    doc = d.build()[0]
    doc['dashboard']['charts'][1]['query']['apl'] += ' | union ' + d.TABLE
    with pytest.raises(ValueError, match='Unbudgeted'):
        d.validate_inputs([doc], 'fixed-end')
