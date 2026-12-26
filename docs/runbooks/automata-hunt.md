# Automata hunt on CT 246

The hunt searches 2D cellular automata rules for gliders and long-lived structure. It runs each
night on the two cards in CT 246 and yields to Ollama. The code lives in `automata-hunt/` of
`petedio-workspace`; `ansible/roles/automata-hunt/files/hunt/` is a copy (`files/SOURCE` names
the commit). `scripts/sync-automata-hunt.sh <workspace clone>` refreshes it. `PET-1190`, `CHG-0011`.

## What runs

| Card | Instance | Shard | Pinned by |
|---|---|---|---|
| RTX 3060 Ti | `automata-hunt@rtx3060ti` | `0/3` | `ollama_coder_gpu` |
| GTX 1660 SUPER | `automata-hunt@gtx1660s` | `1/3` | `ollama_gemma_gpu` |

The Pete-AI laptop takes shard `2/3`. A shard keeps the rules whose id hashes to its index of 3, so no two
cards test the same rule. Each timer starts at 23:30 America/New_York and the run lasts 360 minutes.

## How it yields

Before each batch the runner pauses when any of these hold:

- `/run/automata-hunt.pause` exists.
- A Blender process uses the card.
- The card has under 900 MB free. A resident Qwen model fills the card, and the hunt's CUDA context takes about 300 MB.
- The card is 25% busy or more in at least 2 of 12 samples, taken 0.25 s apart, and again 3 s later.

The 1660 SUPER holds the 4B lane and the embedder, so expect its instance to sit paused most nights. It prints
`yield: paused, low free VRAM` in the journal when it does. Pause is the intended result there. A run that stays paused to its deadline reads no rule and exits 1, so its unit shows failed.

## Run it

```bash
cd ansible
ansible-playbook playbooks/ollama/configure-automata-hunt-246.yml   # converge
systemctl start automata-hunt@rtx3060ti                             # on CT 246, to run now
journalctl -u automata-hunt@rtx3060ti -n 40
```

The converge proves each card: `nvidia-smi -L` must list its UUID, and a cupy kernel run as the `hunt` user with
`CUDA_VISIBLE_DEVICES=<uuid>` must print `6`. A converge that cannot do that fails.

## Read the result

The unit prints `out/<card>/digest-gpu0.json` to the journal when the run ends. The last
`hunt:` line says how many rules it read and how many yields it took. A run that read 0 rules exits non-zero.

## Turn it off

`touch /etc/automata-hunt/disabled` stops new runs. `touch /run/automata-hunt.pause` pauses a run at its next batch.
To remove it, `systemctl disable --now automata-hunt@<card>.timer` for each card.
