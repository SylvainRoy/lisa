resource "google_secret_manager_secret" "lisa" {
  for_each = toset([
    "lisa-gemini-api-key",
    "lisa-google-oauth-client-id",
    "lisa-google-oauth-client-secret",
    "lisa-redis-password",
    "lisa-neo4j-password",
    "lisa-mcp-clients-json",
    "lisa-cloudflared-token",
    "lisa-backup-age-pubkey",
  ])

  secret_id = each.key

  replication {
    auto {}
  }

  depends_on = [google_project_service.required["secretmanager.googleapis.com"]]
}

resource "google_secret_manager_secret_iam_member" "vm_access" {
  for_each = google_secret_manager_secret.lisa

  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.lisa.member
}
