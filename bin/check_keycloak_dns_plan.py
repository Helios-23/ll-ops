#!/usr/bin/env python3
"""Restrict DNS plans to the selected authentication, access or application A records."""
import argparse
from collections import Counter
import json


def check(plan, address, name='auth'):
    if name not in ('auth', 'access'):
        raise ValueError('Only the declared authentication or access host may be added')
    changes = [r for r in plan.get('resource_changes', [])
               if r['mode'] == 'managed' and r['change']['actions'] != ['no-op']]
    if len(changes) != 1 or changes[0]['address'] != 'spaceship_dns_records.root':
        raise ValueError('Expected only the existing Spaceship DNS resource to change')
    change = changes[0]['change']
    if change['actions'] != ['update']:
        raise ValueError('DNS replacement or deletion is forbidden')
    before, after = change['before'], change['after']
    if before['domain'] != 'llight.io' or after['domain'] != before['domain']:
        raise ValueError('DNS domain must remain llight.io')

    def records(value):
        return Counter(json.dumps({k: v for k, v in record.items() if v is not None},
                                  sort_keys=True) for record in value['records'])

    old, new = records(before), records(after)
    additions = list((new - old).elements())
    if old - new or len(additions) != 1:
        raise ValueError('Existing records must remain identical; only one addition is allowed')
    added = json.loads(additions[0])
    if added != {'type': 'A', 'name': name, 'address': address, 'ttl': 3600}:
        raise ValueError('Unexpected added DNS record')
    return len(list(old.elements()))


def check_application_hosts(plan, address):
    """Allow only the four selected app A records while preserving every existing DNS record."""
    names = ('proof', 'architect', 'ucal', 'beacon-beats')
    resources = [row for row in plan.get('resource_changes', []) if row['mode'] == 'managed']
    if any(row['address'] != 'spaceship_dns_records.root' and row['change']['actions'] != ['no-op']
           for row in resources):
        raise ValueError('Application DNS must not change infrastructure or other resources')
    selected = [row for row in resources if row['address'] == 'spaceship_dns_records.root']
    if len(selected) != 1 or selected[0]['change']['actions'] not in (['update'], ['no-op']):
        raise ValueError('Expected an in-place DNS update or unchanged configured records')
    change = selected[0]['change']
    before, after = change['before'], change['after']
    if before['domain'] != 'llight.io' or after['domain'] != before['domain']:
        raise ValueError('Application DNS must remain in llight.io')

    def records(value):
        return Counter(json.dumps({key: item for key, item in row.items() if item is not None},
                                  sort_keys=True) for row in value['records'])

    old, new = records(before), records(after)
    expected = Counter(json.dumps(dict(type='A', name=name, address=address, ttl=3600), sort_keys=True)
                       for name in names)
    if old - new or (new - old) - expected or any(new[row] != 1 for row in expected):
        raise ValueError('Preserve existing records and configure exactly the four app addresses')
    return len(list(old.elements()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan_json')
    parser.add_argument('--address', required=True)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--name', choices=['auth', 'access'], default='auth')
    selection.add_argument('--apps', action='store_true', help='Permit only the four selected application hosts')
    args = parser.parse_args()
    with open(args.plan_json) as source:
        plan = json.load(source)
    if args.apps:
        count = check_application_hosts(plan, args.address)
        print(f'Plan accepted: preserve all {count} existing records; configure only the four application A records')
    else:
        count = check(plan, args.address, args.name)
        print(f'Plan accepted: preserve all {count} existing records; add only {args.name} A {args.address}')
