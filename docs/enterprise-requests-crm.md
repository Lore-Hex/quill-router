# Enterprise requests in Twenty

When a visitor asks for the Token Exchange brochure or security pack, the
request goes to the enterprise inbox by email and the visitor gets the
document. With this switched on, the visitor is then added to People in the
Twenty CRM, or found there by email address, and tagged `BUYER_DECK` or
`SECURITY_PACK`. A new person gets the address and the tag, nothing else. Of an
existing one the call reads the id, the time of the last change, the addresses
and the tags, and writes the tags back with the new one added.

It is off, and stays off until every step below is done.

## Activation

1. In Twenty, People needs a multi-select field with the API name
   `nyteEnterpriseRequestTags` and the options `BUYER_DECK` and
   `SECURITY_PACK`.
2. Create a Twenty role that can read, create and update People and nothing
   else, and an API key with that role.
3. Twenty is on the public subprocessor list (`SYSTEM_SUBPROCESSORS` in
   `src/trusted_router/content/legal.py`), since it would receive visitors'
   addresses. Check that the entry still says what is sent.
   `tests/test_subprocessor_disclosure.py` refuses the switch without it.
4. Put `TWENTY_API_KEY=` in the private deployment key file and run the
   reviewed secret sync. Do not commit the value.
5. Set `TR_TWENTY_ENTERPRISE_ENABLED=true` in `scripts/deploy/rollout.sh` and
   deploy. Until then no process is given the key.
6. Ask for both documents with an address of your own and check that one
   person in Twenty has both tags.

To stop, set the switch back to `false` and deploy.

## What can go wrong

- The CRM is called once the document is sent, so a slow or broken Twenty costs
  neither the visitor's document nor the lead. There is no queue behind it: a
  call that fails, or that a restart or the visitor hanging up cuts off, is not
  repeated, except once at the time when Twenty rejects it or the contact changed
  under it. The request was emailed to the inbox first, so the entry can be made
  by hand.
- The call runs after the response, so the service that answers the form needs CPU
  between requests (`--no-cpu-throttling`, as `trusted-router` has).
- A failure logs `enterprise_brief.crm_unavailable` with a reason and never the
  address. `http_401` or `http_403` is the key or its role, `rejected` usually
  the field or its options, `several_contacts` two people with that address,
  `busy` four calls already waiting for a slow Twenty.
- An existing person is only ever given the tag. Other fields and tags stay, also
  when someone edits the person at the same moment.
