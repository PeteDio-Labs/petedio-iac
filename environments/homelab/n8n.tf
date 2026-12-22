# n8n (LXC 224): n8n: triggers the GPU proposal flow (PET-1272)
#
# Scaffolded by scripts/new-service.py. Read before you merge:
#   * VMID = last IP octet, as everywhere here. 224 was free in the repo and the host notes when
#     the script ran, and nothing reserves it. Check `pvesh` and the open PRs again before you merge.
#   * datastore_id and target_node force REPLACEMENT if changed later. pve03 uses `local`.
#   * `features` is not set here. API tokens cannot set it: roles/lxc-features does, then the
#     operator restarts the container (docs/GOTCHAS.md).
#   * The plan for a new module says "1 to add". Read it, and stop on any destroy.

module "n8n" {
  source = "../../modules/proxmox-lxc"

  vm_id        = 224
  hostname     = "n8n-224"
  ipv4_address = "192.168.50.224/24"

  cores            = 2
  memory_dedicated = 2048
  disk_size        = 16

  datastore_id     = "local"
  target_node      = "pve03"
  template_file_id = "local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst"
  ssh_public_key   = var.ssh_public_key

  description = "n8n: triggers the GPU proposal flow (PET-1272). Managed by Terraform; app by services/configure-n8n.yml."
}

output "n8n_id" {
  description = "VMID of the n8n container."
  value       = module.n8n.vm_id
}
