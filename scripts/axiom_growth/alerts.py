"""Install an edge-triggered Axiom freshness alert using an operator login."""
import json
import os

from email_validator import EmailNotValidError, validate_email

from scripts.axiom_growth.admin_api import api

NAME = 'TrustedRouter growth analytics stale'
QUERY = """['trustedrouter-marketing']
| where event == 'growth.sync_completed'
| summarize observed=max(todatetime(observed_through))
| project lag_minutes=coalesce(datetime_diff('minute',now(),observed),long(999999))"""


def recipients():
    # From the environment, so no address lives in this public repository.
    emails = [e.strip() for e in os.environ.get('AXIOM_ALERT_EMAILS', '').split(',') if e.strip()]
    if not emails or not all(_valid_email(e) for e in emails):
        raise SystemExit('Set AXIOM_ALERT_EMAILS to the comma-separated alert recipients')
    return emails


def _valid_email(value):
    try:
        validate_email(value, check_deliverability=False)
    except EmailNotValidError:
        return False
    return True


def main():
    emails = recipients()
    notifiers = api('GET', '/v2/notifiers')
    notifier = next((r for r in notifiers if r['name'] == NAME), None)
    if notifier is None:
        notifier = api('POST', '/v2/notifiers', {'name': NAME, 'properties': {
            'email': {'emails': emails}}})
    else:
        current = (notifier.get('properties') or {}).get('email', {}).get('emails') or []
        if {e.lower() for e in current} != {e.lower() for e in emails}:
            raise SystemExit(f'The existing notifier "{NAME}" has other recipients than '
                             'AXIOM_ALERT_EMAILS; update one to match before installing')
    monitors = api('GET', '/v2/monitors')
    previous = next((r for r in monitors if r['name'] == NAME), None)
    body = {'name': NAME, 'description': 'No current growth checkpoint for 15 minutes. Check the isolated growth-sync job; missing data is not zero growth.',
            'type': 'Threshold', 'aplQuery': QUERY, 'columnName': 'lag_minutes',
            'operator': 'Above', 'threshold': 15, 'rangeMinutes': 30,
            'intervalMinutes': 5, 'alertOnNoData': True, 'notifyEveryRun': False,
            'notifyByGroup': False, 'triggerAfterNPositiveResults': 2, 'triggerFromNRuns': 2,
            'notifierIds': [notifier['id']], 'disabled': False}
    result = api('PUT', '/v2/monitors/'+previous['id'], body) if previous else api('POST', '/v2/monitors', body)
    print(json.dumps({'monitor': result['id'], 'name': result['name'], 'disabled': result.get('disabled')}))


if __name__ == '__main__':
    main()
