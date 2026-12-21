# warehouse (LXC 254): Log warehouse: ClickHouse, Kafka and Dagster (PET-1202)
#
# Scaffolded by scripts/new-service.py. Read before you merge:
#   * VMID = last IP octet, as everywhere here. 254 was free in the repo and the host notes when
#     the script ran, and nothing reserves it. Check `pvesh` and the open PRs again before you merge.
#   * datastore_id and target_node force REPLACEMENT if changed later. pve03 uses `local`.
#   * `features` is not set here. API tokens cannot set it: roles/lxc-features does, then the
#     operator restarts the container (docs/GOTCHAS.md).
#   * The plan adds two resources: the container and its `proxmox_pool_membership.lxc["warehouse"]`. Stop on any destroy.

module "warehouse" {
  source = "../../modules/proxmox-lxc"

  vm_id        = 254
  hostname     = "warehouse-254"
  ipv4_address = "192.168.50.254/24"

  cores            = 4
  memory_dedicated = 6144
  disk_size        = 80

  datastore_id     = "local"
  target_node      = "pve03"
  template_file_id = "local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst"
  ssh_public_key   = var.ssh_public_key

  description = "Log warehouse: ClickHouse, Kafka and Dagster (PET-1202). Managed by Terraform; app config follows in PET-1203."
}

output "warehouse_id" {
  description = "VMID of the warehouse container."
  value       = module.warehouse.vm_id
}
