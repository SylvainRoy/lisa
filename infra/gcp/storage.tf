data "google_project" "lisa" {
  project_id = var.project_id
}

resource "google_kms_key_ring" "data" {
  name     = "${var.name}-storage"
  location = local.region

  depends_on = [google_project_service.required["cloudkms.googleapis.com"]]
}

resource "google_kms_crypto_key" "data" {
  name            = "${var.name}-data"
  key_ring        = google_kms_key_ring.data.id
  rotation_period = "7776000s"

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_kms_crypto_key_iam_member" "compute" {
  crypto_key_id = google_kms_crypto_key.data.id
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = "serviceAccount:service-${data.google_project.lisa.number}@compute-system.iam.gserviceaccount.com"

  depends_on = [google_project_service.required["compute.googleapis.com"]]
}

resource "google_compute_disk" "data" {
  name = "${var.name}-data"
  type = "pd-balanced"
  size = var.data_disk_size_gb

  disk_encryption_key {
    kms_key_self_link = google_kms_crypto_key.data.id
  }

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_kms_crypto_key_iam_member.compute]
}
