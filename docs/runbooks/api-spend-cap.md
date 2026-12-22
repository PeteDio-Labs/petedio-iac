# API spend cap

The hosted Anthropic spend cap is $50 a month in the deploy file. The gateway refuses a hosted call with `budget_blocked` once the month's spend reaches the cap. To read the live value, query the running service, because the deploy file and the code can differ from what runs.

## Where the cap comes from

| Source | Value | Path |
|---|---|---|
| Deploy variable | `llm_gateway_anthropic_monthly_cap_usd: 50` (Pedro, 2026-12-21, `CHG-0012`) | `ansible/playbooks/configure-pete-bot.yml` in this repo |
| Environment template | Renders `LLM_ANTHROPIC_MONTHLY_CAP_USD` from that variable | `ansible/playbooks/templates/llm-gateway.env.j2` in this repo |
| Gateway default | `100` when `LLM_ANTHROPIC_MONTHLY_CAP_USD` and `LLM_HAIKU_MONTHLY_CAP_USD` are unset | `src/llm/runtime.ts` in `thalamus` (`capUsd`) |

Values read from `origin/main` of each repo: this repo at `8747857`, `thalamus` at `f83dc5c`.

## Read the live cap

To read the cap that the running service enforces, call its usage endpoint, `/api/llm/usage`. The response carries `capUsd`, `hostedSpendUsd` and `remainingUsd`. A file never overrides that read.

## What the gateway refuses

The gateway checks the cap before each hosted call (`src/llm/gateway.ts` in `thalamus`). A call past the cap returns HTTP 429 with result `budget_blocked`.

The gateway restores the month's spend from Loki (`job="llm-gateway"`, `event="llm_call"`) at start, so a restart keeps the count (`restoreSpend` in `src/llm/tracker.ts`). If Loki does not answer at start, the cap can undercount that month.

## Set the cap on a new lane

To add a paid model lane, set the cap first:

1. In the Anthropic Console, create a workspace for the lane. Set its monthly spend limit and a notification threshold of 80%.
2. Create the lane's key inside that workspace only. A key from the default workspace has no cap.
3. Place the key with a script that Pedro runs. No session places a credential.
4. Set `llm_gateway_anthropic_monthly_cap_usd` in the deploy file.

The Console limit is the hard cap. The gateway's guard is a second check and cannot replace it.

## Check which code calls the API

To find callers in `pete-bot`, run this from its repo root:

```bash
grep -rIn "api.anthropic.com\|ANTHROPIC_API_KEY" src/; rc=$?
case $rc in
  0) echo "a caller exists: check its cap" ;;
  1) echo "no caller: grep read src/ and found no match" ;;
  *) echo "grep failed (status $rc): nothing was examined" >&2; exit "$rc" ;;
esac
```

The command reads `src/` only. A caller outside it, such as a script, is not covered.
