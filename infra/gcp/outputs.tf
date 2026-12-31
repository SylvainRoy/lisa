output "project_id" {
  value = var.project_id
}

output "zone" {
  value = var.zone
}

output "instance_name" {
  value = google_compute_instance.lisa.name
}

output "instance_internal_ip" {
  value = google_compute_instance.lisa.network_interface[0].network_ip
}

output "data_disk_device" {
  value = "/dev/disk/by-id/google-${google_compute_disk.data.name}"
}

output "data_disk_key" {
  value = google_kms_crypto_key.data.id
}

output "vm_service_account" {
  value = google_service_account.lisa.email
}

output "secret_ids" {
  value = sort(keys(google_secret_manager_secret.lisa))
}
