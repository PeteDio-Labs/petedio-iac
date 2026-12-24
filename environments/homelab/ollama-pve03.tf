# ollama-252 (LXC 252) — a small Ollama container on pve03, for the RTX 3050 Mobile (GA107M, about
# 4 GB). It is the last-resort lane of the GPU pool: the llm-gateway tries the laptop, then the
# 3060 Ti on CT 246, and falls to this card when both are down. Pedro asked for it on 2026-12-18.
#
# 252 is the next free number in the 2xx apps block (251 is code-ide). VMID = last IP octet.
# Terraform owns existence, hardware and network only. Ansible owns the rest:
#   - the NVIDIA kernel module on pve03    playbooks/proxmox/configure-pve03-gpu.yml
#   - the devN entries and nesting         roles/lxc-gpu and roles/lxc-features ("252")
#   - the userspace driver, Ollama,        playbooks/ollama/configure-ollama-252.yml
#     the allowlist and the model
# device_passthrough and features are both in the module's ignore_changes for that reason, so the
# plan stays clean whether Ansible has run or not.
#
# The container is small on purpose. pve03 commits about three times its 15 GiB to guests, and
# the model lives in the card's VRAM, so RAM covers the Ollama process and its page cache.
# The limit is 4096 MB and not 2048: the NVIDIA userspace installer was killed (rc 137) at 2048
# (PET-1085).
# The three fields that have each broken a container here are set as code-ide.tf sets them:
# datastore "local" (pve03 has no thin pool), bridge vmbr0 (the module default) and an explicit
# target_node.

module "ollama_pve03" {
  source = "../../modules/proxmox-lxc"

  vm_id        = 252
  hostname     = "ollama-252"
  ipv4_address = "192.168.50.252/24"

  cores            = 2
  memory_dedicated = 4096
  memory_swap      = 512
  disk_size        = 16

  datastore_id     = "local"
  target_node      = "pve03"
  template_file_id = "local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst"
  ssh_public_key   = var.ssh_public_key

  # True, so the container starts when pve03 boots. It idles with no GPU until the driver play has run.
  start_on_boot = true

  description = "Ollama on pve03's RTX 3050 Mobile: the last-resort lane of the GPU pool. Managed by Terraform; driver by proxmox/configure-pve03-gpu.yml, service by ollama/configure-ollama-252.yml."
}

output "ollama_pve03_id" {
  description = "VMID of the Ollama container on pve03."
  value       = module.ollama_pve03.vm_id
}
