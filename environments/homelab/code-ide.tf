# code-ide-251 — a browser IDE for coding-interview practice (PET-1056).
#
# code-server serves the PeteDio-Labs/coding-interview repo, a local Qwen model on Ollama 246 tutors
# through the Continue extension, and a timer commits and pushes the work. No Claude quota is used.
#
# 251 is the next free number in the 2xx apps block (250 is runner-write). VMID = last IP octet.
# TF owns existence, hardware and network only. code-server, Bun, the clone, the tutor config, the
# timer and the origin firewall belong to services/configure-code-ide.yml and roles/code-ide.
#
# The three fields that have each broken a container here are set the same way media-dash.tf sets
# them: datastore "local" (pve03 has no local-lvm), bridge vmbr0 (the module default) and an
# explicit target_node. `features` is Ansible's (roles/lxc-features declares 251).

module "code_ide" {
  source = "../../modules/proxmox-lxc"

  vm_id        = 251
  hostname     = "code-ide-251"
  ipv4_address = "192.168.50.251/24"

  cores            = 2
  memory_dedicated = 3072
  disk_size        = 16

  # Stopped on purpose since 2026-12-28 (PET-1061, AL-0H085). Without this, an apply sets start on boot
  # again and a pve03 reboot starts the guest. Set it back to true when the IDE is wanted again.
  start_on_boot = false

  datastore_id     = "local"
  target_node      = "pve03"
  template_file_id = "local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst"
  ssh_public_key   = var.ssh_public_key
  description      = "Coding-interview practice IDE (PET-1056). Managed by Terraform; app by configure-code-ide.yml."
}

output "code_ide_id" {
  description = "VMID of the coding-interview IDE container."
  value       = module.code_ide.vm_id
}
