# Operator setup and provider requirements

Use Bash or Zsh, Python 3.9+ with venv and OpenSSH with Ed25519 signing.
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
