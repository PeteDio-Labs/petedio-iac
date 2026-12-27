# Vendored Ansible collections

These are the Galaxy collections `../requirements.yml` installs. CI and deploys read them
from the checkout, so a `galaxy.ansible.com` outage doesn't block them.

Each file is built with `ansible-galaxy collection build` from the tag of the collection's
own repository under `github.com/ansible-collections`.

`collections.json` lists each version, its repository and its commit.

The file contents of `community.general`, `ansible.posix` and
`community.library_inventory_filtering_v1` matched the published copies in the PyPI
package `ansible==15.1.0`, file by file. The other three versions aren't in that package.

`SHA256SUMS` catches a damaged or swapped file. It doesn't prove where a file came from,
because one PR can change both. Review a change here against the tag and commit.

## Upgrade

Run these from the repository root. `apply` and `sync` need `ansible-galaxy` on `PATH`.

1. `bun scripts/update-collections.ts check` lists newer releases.
2. `bun scripts/update-collections.ts apply` builds the releases that are at least 7 days old.
3. `bun scripts/update-collections.ts sync ../petedio-media-iac` gives the media repo the same copies.
4. Open one pull request in each repository.

A new major version is reported and not applied. To take it, read its changelog, then pass
`--major`.

The weekly patch window doesn't read this directory. It installs the pinned `ansible`
package in `scripts/lab-ansible-requirements.txt`.
