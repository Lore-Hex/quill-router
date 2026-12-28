# Rotating an Azure Key Vault secret

Every secret in the Azure vault carries an expiry date, 180 days from when
its current version was written. This is how to replace one before that
date.

Expiry dates, owners and who can run each step are in the private
compliance repository's credential register, not here.

## When

- The expiry check posts a notice: at 60 and 30 days, then daily from 7.
- A credential may have been exposed. Do not wait for a date.

The date is a deadline, not a cutoff. Key Vault still serves an expired
secret, so nothing stops at midnight. A late rotation fails a compliance
check and is still worth finishing calmly.

## The rules

1. **Every new version gets an expiry.** The deploy scripts set one. A
   hand-run `az keyvault secret set` needs `--expires`, 180 days out.
2. **Confirm the consumer on the new version before touching the old one.**
3. **Disable the old version, never delete it.** A disabled version can be
   re-enabled in one command. Leave it disabled for a week, then leave it.
4. **One secret at a time.** Finish and verify one before starting the next.
5. **Record it** in the credential register: date, new expiry, who.

Setting or changing an expiry on its own does not create a new version and
does not affect anything reading the secret.

## The enclave bootstrap bundle

Read by every Azure enclave at start, from one pinned version. The pin is
part of the enclave's measurement, so a new version reaches an enclave only
through a deploy.

The procedure lives with the tools, in `quill-cloud-proxy`
`docs/runbooks/azure-enclave.md`: seal a new version, update the version in
`tools/azure-bundle.manifest`, merge, then roll out one region at a time and
verify attestation in each before starting the next.

Sealing the same values again gives a new version and a new date but rotates
nothing. If the reason is exposure, replace the affected provider key at the
provider first, then seal.

The old version stays readable, so an enclave still pinned to it keeps
starting. Disable it only once no region pins it.

## The control plane's ClickHouse read password

Read by the control plane container app through a Key Vault reference to one
version. The node holds only the password's hash.

1. Write a new version with an expiry.
2. Run `scripts/deploy/azure_clickhouse.sh`. Against the existing node it
   reads the current version and rewrites the reader's hash.
3. Run `scripts/deploy/azure_control_plane.sh`. It points the app's
   reference at the current version and starts a new revision.
4. Check the app's analytics pages load, and that the new revision is the
   one serving.

Between steps 2 and 3 the running app holds the old password and its
analytics reads fail. Run the two back to back, outside busy hours.

To go back: re-enable the old version if disabled, write its value as a new
version, and repeat steps 2 and 3.

## The ClickHouse default password

Read on the node only: when the node first boots, and when the drain is
installed.

No script rotates this. `azure_clickhouse.sh` refuses to change the password
of an existing node on purpose. A rotation is a change on the node to
`/etc/clickhouse-server/users.d/default-password.xml`, a new secret version,
and a drain reinstall (below) so the drain picks it up. Plan it, and write
the steps into this runbook the first time it is done.

## The drain's Postgres password

Read on the node when the drain is installed, and kept in its environment
file.

1. Change the role's password in Postgres. This needs the database admin.
2. Write the same value as a new version with an expiry.
3. Run `scripts/deploy/azure_clickhouse_drain_install.sh`. It reads both
   passwords again and restarts the drain.
4. Check the drain is active and the outbox backlog is falling.

Between steps 1 and 3 the drain cannot connect and rows wait in the outbox.
They are not lost. The backlog alarm is the bound, so keep the gap short.

## Keys

The vault's wrap keys also carry expiry dates and are watched by the same
check. Releasing and unwrapping keep working after a key's date. Replacing
the bundle's wrap key means sealing the bundle to the new key and rolling
out every region, so treat it as a bundle rotation with one extra step, and
plan it well ahead of the date.
