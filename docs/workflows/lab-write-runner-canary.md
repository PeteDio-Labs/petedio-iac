# lab-write-runner-canary

Source: `.github/workflows/lab-write-runner-canary.yml`

| | |
|---|---|
| **Trigger** | `workflow_dispatch`. |
| **Runner** | `runner-write-250` (label `[self-hosted, linux, x64, lab-write]`). |
| **Touches** | Nothing. |
| **Vault** | None. |
| **Secrets** | None. |
| **Gates** | <br>• **The run must end red.** The runner's gate refuses a job from a workflow file it does not list, before any step runs.<br>• A green run means the gate is not in force. Do not approve a gated apply until `services/configure-runner-write.yml` converges again. |
| **Run it** | `gh workflow run lab-write-runner-canary.yml --ref main`, and once more with `--ref <any branch>`. Both runs must fail with `lab-write gate: REFUSED` in the log. |

The runner and its gate: [`docs/runbooks/lab-write-runner.md`](../runbooks/lab-write-runner.md).
