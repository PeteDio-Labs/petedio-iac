# ci-worker-226..229: bulk x64 CI runners (PET-692). The one number is the default of
# `ci_worker_count` below. 0 declares nothing, so merging this file creates no guest.
#
# Raising the count creates containers on merge. Lowering it destroys containers, which
# the apply job holds for one `lab-write` approval. Terraform owns the containers only:
# scripts/runner-fleet.ts registers, converges and unregisters the runners. The order is
# in docs/runbooks/ci-workers.md.
#
# Built from the template, never cloned from 232 or 233: a clone would copy that
# runner's registration key and its job leftovers.
#
# They hold no credential at rest. A job that lands on one receives whatever that job
# mints, exactly as on 232 and 233.

variable "ci_worker_count" {
  description = "Number of bulk CI runners, 0 to 4. scripts/runner-fleet.ts reads this default."
  type        = number
  default     = 0

  validation {
    # VMIDs stop at .229, and 225 is Barrier, so a larger count would run into VMID 230.
    condition     = var.ci_worker_count >= 0 && var.ci_worker_count <= 4 && floor(var.ci_worker_count) == var.ci_worker_count
    error_message = "ci_worker_count must be a whole number from 0 to 4."
  }
}

locals {
  # VMID = last octet.
  ci_workers = { for i in range(var.ci_worker_count) : "ci-worker-${226 + i}" => 226 + i }
}

module "ci_worker" {
  source   = "../../modules/proxmox-lxc"
  for_each = local.ci_workers

  vm_id          = each.value
  hostname       = each.key
  ipv4_address   = "192.168.50.${each.value}/24"
  ssh_public_key = var.ssh_public_key

  # pve03: 8 cores and the most free memory and disk. It has no thin pool, so `local`.
  target_node      = "pve03"
  cores            = 2
  memory_dedicated = 2048
  memory_swap      = 512
  disk_size        = 20
  datastore_id     = "local"
  bridge           = "vmbr0"
  template_file_id = "local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst"

  description = "Bulk GitHub Actions runner (PET-692). Managed by Terraform."
}
