# hippocampus (LXC 253): Claude's home: journal, notes and nightly tidy (PET-1152)
#
# Scaffolded by scripts/new-service.py. Read before you merge:
#   * VMID = last IP octet, as everywhere here. 253 was free in the repo and the host notes when
#     the script ran, and nothing reserves it. Check `pvesh` and the open PRs again before you merge.
#   * datastore_id and target_node force REPLACEMENT if changed later. pve03 uses `local`.
#   * `features` is not set here. API tokens cannot set it: roles/lxc-features does, then the
#     operator restarts the container (docs/GOTCHAS.md).
#   * The plan for a new module says "1 to add". Read it, and stop on any destroy.

module "hippocampus" {
  source = "../../modules/proxmox-lxc"

  vm_id        = 253
  hostname     = "hippocampus-253"
  ipv4_address = "192.168.50.253/24"

  cores            = 1
  memory_dedicated = 1024
  disk_size        = 8

  datastore_id     = "local"
  target_node      = "pve03"
  template_file_id = "local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst"
  ssh_public_key   = var.ssh_public_key

  description = "Claude's home: journal, notes and nightly tidy (PET-1152). Managed by Terraform; app by services/configure-hippocampus.yml."
}

output "hippocampus_id" {
  description = "VMID of the hippocampus container."
  value       = module.hippocampus.vm_id
}
