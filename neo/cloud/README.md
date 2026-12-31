# Neo Cloud provisioner (operator runbook)

One Neo server per org, at `<org>.<base domain>`, built by the same signed
installer self-hosters use. For now an operator runs one command per org.

`python3 -m neo.cloud.provision` has three commands: `create`, `status` and
`teardown`. It uses only the standard library, so it runs from a laptop with a
checkout of this repo.

## Safety

- **Dry-run is the default.** Without `--apply`, a command prints the steps it
  would run and makes no network call at all.
- **`--apply` needs a second key.** It also needs `NEO_CLOUD_APPLY_OK=1` in the
  environment, because a droplet starts billing the moment it exists. Without
  that variable the command stops before it builds any API client (exit 2).
- **Teardown exports before it deletes.** It pulls state.db (and storage.db)
  snapshots plus the workspaces to `--export-dir`, then checks that the
  archive opens and contains state.db. If any part of that fails, nothing is
  deleted. `--discard-data` skips the export, and it needs
  `NEO_CLOUD_DISCARD_DATA_OK=1` as well.
- **The DigitalOcean token** is read from `NEO_CLOUD_DO_TOKEN`. It never goes
  into output, error messages or the ledger.
- **An invite code** passed with `--invite-file` is sent over SSH stdin, never
  on a command line. The server deletes it after the install.
- **SSH** is allowed only from `--operator-ip`. Ports 80 and 443 are open to
  everyone (for Let's Encrypt and the app).

## Before the first org (one-time, needs the operator)

These steps are signups or purchases, so the tool never does them.

1. Get a DigitalOcean account and an API token with read and write scope.
   Export it as `NEO_CLOUD_DO_TOKEN`.
2. Get a DNS zone for the base domain. The first provider is Google Cloud
   DNS through the `gcloud` CLI. Sign in with `gcloud auth login`, then set
   `NEO_CLOUD_DNS_PROJECT` and `NEO_CLOUD_DNS_ZONE` (or pass `--dns-project`
   and `--dns-zone`). The base domain is always a parameter, never hardcoded.
3. Set up a release feed host serving `install.sh`
   (`NEO_CLOUD_FEED_HOST`, or `--feed-host`).
4. Have an SSH key pair. The default is `~/.ssh/id_ed25519.pub`.

To add another DNS provider, implement `get_a`, `set_a` and `delete_a`, then
register it in `DNS_PROVIDERS`.

## Create

1. Mint an invite in the publisher's Settings > Invites and save it to a file.
   You can skip this if the admin's email already has an email invite.
2. Look at the plan:

   ```bash
   python3 -m neo.cloud.provision create --org acme --domain neo.example.org \
     --admin-email admin@acme.example --operator-ip "$(curl -s https://ifconfig.me)" \
     --invite-file ./acme-invite.txt
   ```

3. Run it for real:

   ```bash
   NEO_CLOUD_APPLY_OK=1 python3 -m neo.cloud.provision create ... --apply
   ```

What `--apply` does, in order:

1. Registers the SSH key.
2. Creates the per-org firewall. It is attached by tag, so it applies before
   the droplet boots.
3. Creates the droplet: Ubuntu 24.04, backups on, tag `neo-org-<org>`.
4. Writes the A record.
5. Waits for DNS to resolve.
6. Runs the feed's `install.sh --domain <org>.<base> --admin-email ... --env prod` over SSH.
7. Checks `https://<org>.<base>/healthz`.

If the health check fails (usually because the certificate step ran before
DNS had propagated), the tool re-runs the installer once and checks again.

The installer's output streams to your terminal. It includes the one-time
**setup code**. The setup link goes to the admin by email. Give them the code
by a different channel, such as a phone call or text.

Every step looks for what an earlier run already made before it creates
anything. If a run fails partway, fix the cause and run the same command
again.

## Status (read only, no `--apply` needed)

```bash
python3 -m neo.cloud.provision status --org acme --domain neo.example.org
```

The output is JSON with: the droplet's ID, status, IP, size and region; the
A record; what the name resolves to; `/healthz`; and the ledger's state.

## Teardown

```bash
python3 -m neo.cloud.provision teardown --org acme --domain neo.example.org --export-dir ./exports
NEO_CLOUD_APPLY_OK=1 python3 -m neo.cloud.provision teardown ... --apply
```

The order is: export and verify, then delete the droplet, then the firewall,
then the DNS record. Give the archive (`<org>-<droplet>-<utc>.tar.gz`, mode
0600) to the org. Cancelling billing is a separate step.

## Ledger

The ledger is a JSON file at `~/.neo-cloud/ledger.json`, mode 0600.
`NEO_CLOUD_LEDGER` changes the path. It records each org's host, droplet ID,
IP, firewall ID, state and a list of events with times. It refuses to live
inside the repo, because it names customers. SSH host keys are kept in
`known_hosts` next to it.

## Cost per org

Each org costs one server plus its backups. See the provider's price list for
current amounts.

| Item | Size |
|---|---|
| Default server | DigitalOcean `s-2vcpu-4gb` (meets install.sh preflight) |
| Backups | +20% of the server price |
| Server for a busier org | `s-4vcpu-8gb`, with backups |

## Tests

```bash
PYTHONPATH=. python3 -m pytest neo/web/tests/test_neo_cloud_provision.py -q
```

The tests use fakes only: no network, no cloud and no spending. The apply
gate and the export-before-delete order were mutation-tested. Each guard was
broken on purpose, and a test failed every time.
