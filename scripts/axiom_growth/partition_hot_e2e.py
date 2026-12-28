"""Qualify real delivery for one synthetic linked workspace; never open a marketing dataset."""
import argparse
import json
import uuid

import httpx

from scripts.axiom_growth import partition_e2e as e2e
from scripts.axiom_growth import partition_hot_bench as hot
from scripts.axiom_growth.partition_store import Transaction


class Wire:
    def __init__(self, dataset):
        self.dataset = dataset
        self.source_count = self.delivered = 0

    def source(self, step, rows):
        self.dataset.write('source', step, 0, rows)
        actual = [tuple(r) for r in self.dataset.read('source', step, len(rows))]
        if rows != actual:
            raise ValueError('input readback differs from synthetic source')
        self.source_count += len(rows)
        return actual

    def drain(self, store, step, expected):
        sent = 0

        def send(batch):
            nonlocal sent
            self.dataset.write('delivered', step, sent, batch)
            sent += len(batch)

        Transaction(store).drain(send)
        unseen = dict(expected)
        if sent != len(unseen):
            raise ValueError('outbox count differs from reference')
        for row in self.dataset.read('delivered', step, sent):
            if unseen.pop(row['event_id'], None) != row:
                raise ValueError('delivered content differs from linked-workspace oracle')
        if unseen or Transaction(store).head.get('outbox'):
            raise ValueError('missing delivery or pending outbox')
        self.delivered += sent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scale', type=int, choices=(10, 100), required=True)
    parser.add_argument('--live-isolated', action='store_true', required=True)
    args = parser.parse_args()
    run = uuid.uuid4().hex
    print(json.dumps({'run':run, 'scale':args.scale, 'mode':'linked-cloud'}), flush=True)
    with httpx.Client(timeout=45, follow_redirects=False) as http, e2e.qualification_token(run) as token:
        wire = Wire(e2e.IsolatedDataset(http, run, token))
        store = e2e.ShadowObjects(http, e2e.OperatorToken(), e2e.BUCKET, 'qa/' + run + '/')
        result = hot.run(store, 5556*args.scale, 84*args.scale, linked=True, progress=True,
                         bisect=False, wire=wire)
        print(json.dumps({'run':run, 'scale':args.scale, 'source_rows':wire.source_count,
                          'destination_rows':wire.delivered, **result}), flush=True)
        if 'error' in result:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
