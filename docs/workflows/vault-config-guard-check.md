# vault-config-guard-check

Source: `.github/workflows/vault-config-guard-check.yml`

| | |
|---|---|
| **Trigger** | `pull_request`. |
| **Runner** | GitHub-hosted `ubuntu-latest`. |
| **Touches** | Nothing. It runs `scripts/test-vault-config-guard.py` and `scripts/test-vault-config-watch.py`. |
| **Vault** | None. |
| **Secrets** | None. |
| **Gates** | <br>• Red when a test fails.<br>• Red when fewer tests ran than the floor in the last step, so a test file that collects nothing cannot pass. Raise the floor when you add tests. |
| **Run it** | Open or update a pull request. Locally: `python3 scripts/test-vault-config-guard.py && python3 scripts/test-vault-config-watch.py`. |
