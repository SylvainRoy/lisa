resource "google_service_account" "lisa" {
  account_id   = "${var.name}-vm"
  display_name = "Lisa VM runtime"

  depends_on = [google_project_service.required["iam.googleapis.com"]]
}

resource "google_project_iam_member" "vm_writers" {
  for_each = toset(["roles/logging.logWriter", "roles/monitoring.metricWriter"])

  project = var.project_id
  role    = each.key
  member  = google_service_account.lisa.member

  depends_on = [google_project_service.required]
}

resource "google_iap_tunnel_instance_iam_member" "operator" {
  for_each = var.operator_members

  instance = google_compute_instance.lisa.name
  role     = "roles/iap.tunnelResourceAccessor"
  member   = each.value

  condition {
    title      = "lisa_admin_ports"
    expression = "destination.port in [${join(", ", local.iap_tcp_ports)}]"
  }

  depends_on = [google_project_service.required["iap.googleapis.com"]]
}

resource "google_compute_instance_iam_member" "os_login" {
  for_each = var.operator_members

  instance_name = google_compute_instance.lisa.name
  role          = "roles/compute.osAdminLogin"
  member        = each.value
}

resource "google_service_account_iam_member" "os_login" {
  for_each = var.operator_members

  service_account_id = google_service_account.lisa.name
  role               = "roles/iam.serviceAccountUser"
  member             = each.value
}

resource "google_project_iam_custom_role" "instance_power" {
  role_id = replace("${var.name}_instance_power", "-", "_")
  title   = "Lisa instance power and maintenance"
  permissions = [
    "compute.instances.get",
    "compute.instances.setMetadata",
    "compute.instances.start",
    "compute.instances.stop",
  ]

  depends_on = [google_project_service.required["iam.googleapis.com"]]
}

resource "google_compute_instance_iam_member" "operator_power" {
  for_each = var.operator_members

  instance_name = google_compute_instance.lisa.name
  role          = google_project_iam_custom_role.instance_power.name
  member        = each.value
}

resource "google_project_iam_custom_role" "operator_discovery" {
  role_id = replace("${var.name}_operator_discovery", "-", "_")
  title   = "Lisa operator discovery"
  permissions = [
    "compute.instances.list",
    "compute.projects.get",
    "compute.zoneOperations.get",
    "compute.zones.get",
    "compute.zones.list",
    "resourcemanager.projects.get",
  ]

  depends_on = [google_project_service.required["iam.googleapis.com"]]
}

resource "google_project_iam_member" "operator_discovery" {
  for_each = var.operator_members

  project = var.project_id
  role    = google_project_iam_custom_role.operator_discovery.name
  member  = each.value
}
