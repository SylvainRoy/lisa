variable "project_id" {
  type        = string
  description = "ID of the existing, billing-enabled GCP project dedicated to Lisa."
}

variable "zone" {
  type        = string
  description = "Zone supporting the chosen Confidential VM configuration; the subnet and key use its region."
  default     = "us-central1-a"

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+-[a-z]$", var.zone))
    error_message = "Provide a Compute Engine zone such as us-central1-a."
  }
}

variable "name" {
  type        = string
  description = "Name prefix for Lisa infrastructure, excluding the fixed Lisa secret IDs."
  default     = "lisa"

  validation {
    condition     = can(regex("^[a-z]([a-z0-9-]{0,18}[a-z0-9])?$", var.name))
    error_message = "Use 1–20 lowercase letters, digits or hyphens, starting with a letter and not ending with a hyphen."
  }
}

variable "machine_type" {
  type        = string
  description = "N2D machine type for AMD Milan SEV. Verify availability and quota in the selected zone."
  default     = "n2d-standard-4"

  validation {
    condition     = startswith(var.machine_type, "n2d-")
    error_message = "Select an n2d-* machine type for this AMD Milan SEV configuration."
  }
}

variable "boot_image" {
  type        = string
  description = "Compute Engine image with AMD SEV, Shielded VM/Secure Boot and OS Login support."
  default     = "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64"
}

variable "subnet_cidr" {
  type        = string
  description = "Primary IPv4 range for the Lisa subnet."
  default     = "10.80.0.0/24"

  validation {
    condition     = can(cidrnetmask(var.subnet_cidr))
    error_message = "Provide an IPv4 CIDR range."
  }
}

variable "data_disk_size_gb" {
  type        = number
  description = "Size of the separate Lisa data disk in GiB."
  default     = 100

  validation {
    condition     = var.data_disk_size_gb >= 10 && floor(var.data_disk_size_gb) == var.data_disk_size_gb
    error_message = "The data disk size must be a whole number of at least 10 GiB."
  }
}

variable "operator_members" {
  type        = set(string)
  description = "IAM users/groups (user:email or group:email) allowed to administer the Lisa VM."

  validation {
    condition = length(var.operator_members) > 0 && alltrue([
      for member in var.operator_members : can(regex("^(user|group):[^@\\s]+@[^@\\s]+$", member))
    ])
    error_message = "Provide at least one user:email or group:email IAM principal."
  }
}
