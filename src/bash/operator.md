# Operator setup and provider requirements

Use Bash or Zsh, GNU Make, Python 3.9+ with venv and OpenSSH with Ed25519 signing.
The installer creates a private Python environment in
`~/.local/share/dcpu/operator` and installs PTColors 1.2.0. Shell helpers print
plain text until the formatter is available. Install or update each account
before starting the service. Startup needs no package download.
Protect `~/.eci-operator` (0700) and its files (0600). Use separate OS accounts
for clients who must not share file access.

- **Client** — Save the host UID in `host.uid`. Keep the key at `~/.ssh/eci-IDENTITY`
  or use the public key there with an SSH agent.
- **Host** — In `policy.json`, give each `operators` entry an Ed25519 public `key` without
  a comment, the expiry time in Unix seconds (`expires`) and an `apps` map of allowed verbs.
  Install `APPLICATION.py` or `APPLICATION.pyz` alongside the policy. Set the
  `providers` entry's `sha256`, optional `environment` allowlist and `format`
  (`zipapp` for a package). The host reserves `HOME` and `PATH`.
- **Provider** — Check the operation, identity, job and JSON claim on every call.
  For `authorize-submit` and `authorize-recover`, return a positive integer for `minutes`
  and a lowercase SHA-256 `digest`. Recheck the plan before execution. Recovery
  must never start a new job. Keep subprocesses in the provider's process group.
  The supervisor keeps running if the listener exits and stops the group at
  the deadline. Return only authorized JSON. For files in
  `APPLICATION/runs/UUID`, map the allowed names to SHA-256 hashes in `artifacts`.

See the [operator service](operator_service.py) for the request and response formats.

## Diagnose a failure

Open a new shell after updating. Use `eci-operator start` only when no listener
owns the lock. Use `eci-operator VERB IDENTITY APPLICATION JOB` in a second shell.
An older listener accepts the signed protocol but cannot report local stages.

Read the code in the terminal that printed it. Share only the code and time.
For C07–C11, have the owner reconcile the job before any further action.
Never repeat a submission or remove a lock, socket or claim to diagnose a failure.

| Client | Stage |
| --- | --- |
| C_SYNTAX | Supply one Compose profile. Pass native verbs to `eci-operator`. |
| C_INSTALL / C00 | Make, installed runtime or script / private account directory |
| C01 / C02 | Arguments / host UID file |
| C03 / C04 | Socket owner and type / connection |
| C05 / C06 | Listener challenge / SSH signing |
| C07 / C08 | Transmission / reply. The outcome is unknown. |
| C09 | The listener refused the request. Ask the owner for the listener code. |
| C10 / C11 | Artifact verification / local output |

| Listener | Stage |
| --- | --- |
| L00 / L01 | Socket directory / policy file |
| L02 / L03 / L04 | Listener lock / socket setup / service loop |
| L05 / L06 | Request framing / grant or signature verification |
| L07 / L08 / L09 | Provider verification / job lookup / dispatch |
| L10 / L11 | Artifact delivery / response encoding |
| P_TIMEOUT / P_EXIT | Provider deadline / other unsuccessful exit |
| P80–P89 | Reserved provider exits. Consult the installed provider's code table. |

The listener keeps provider output and internal codes off the denial response.

The listener sends each denial before queuing its local code. A single
writer drains up to 16 pending codes. If stderr stalls and the queue fills,
the listener drops new codes and continues handling requests.

After a failed submission or recovery, the host owner can read
`~/.eci-operator/APPLICATION.JOB.diagnostic` even if the listener has exited.
The supervisor records only the failure code. The next accepted recovery
clears it. A missing file cannot establish success. Check the job state.

An interrupted client reports C07–C11 if transmission has begun. A closed
output pipe reports C11. Reconcile the job before repeating any operation.
