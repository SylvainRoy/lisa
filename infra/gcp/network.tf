locals {
  iap_tcp_ports = ["22", "8000", "8080"]
}

resource "google_compute_network" "lisa" {
  name                    = "${var.name}-vpc"
  auto_create_subnetworks = false

  depends_on = [google_project_service.required["compute.googleapis.com"]]
}

resource "google_compute_subnetwork" "lisa" {
  name                     = "${var.name}-subnet"
  network                  = google_compute_network.lisa.id
  ip_cidr_range            = var.subnet_cidr
  private_ip_google_access = true
}

resource "google_compute_router" "lisa" {
  name    = "${var.name}-router"
  network = google_compute_network.lisa.id
}

resource "google_compute_router_nat" "lisa" {
  name                               = "${var.name}-nat"
  router                             = google_compute_router.lisa.name
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "LIST_OF_SUBNETWORKS"

  subnetwork {
    name                    = google_compute_subnetwork.lisa.id
    source_ip_ranges_to_nat = ["PRIMARY_IP_RANGE"]
  }
}

resource "google_compute_firewall" "iap" {
  name                    = "${var.name}-allow-iap"
  network                 = google_compute_network.lisa.id
  direction               = "INGRESS"
  source_ranges           = ["35.235.240.0/20"]
  target_service_accounts = [google_service_account.lisa.email]

  allow {
    protocol = "tcp"
    ports    = local.iap_tcp_ports
  }
}
