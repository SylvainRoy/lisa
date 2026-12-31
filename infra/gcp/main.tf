locals {
  region = regex("^(.+)-[a-z]$", var.zone)[0]
}

resource "google_compute_instance" "lisa" {
  name             = var.name
  machine_type     = var.machine_type
  min_cpu_platform = "AMD Milan"

  boot_disk {
    initialize_params {
      image = var.boot_image
      size  = 30
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.data.id
    device_name = google_compute_disk.data.name
    mode        = "READ_WRITE"
  }

  network_interface {
    subnetwork = google_compute_subnetwork.lisa.id
    stack_type = "IPV4_ONLY"
  }

  confidential_instance_config {
    enable_confidential_compute = true
    confidential_instance_type  = "SEV"
  }

  scheduling {
    on_host_maintenance = "MIGRATE"
    automatic_restart   = true
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  metadata = {
    enable-oslogin         = "TRUE"
    block-project-ssh-keys = "TRUE"
  }

  service_account {
    email  = google_service_account.lisa.email
    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
  }

  lifecycle {
    ignore_changes = [metadata["lisa-maintenance"]]
  }

  depends_on = [
    google_compute_router_nat.lisa,
    google_project_service.required["oslogin.googleapis.com"],
  ]
}
