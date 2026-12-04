variable "vpc_id" {
  type        = string
  description = "Existing dedicated benchmark VPC. This case does not own it."
  validation {
    condition     = can(regex("^vpc-[a-z0-9]+$", var.vpc_id))
    error_message = "A real vpc-* identifier is required."
  }
}

variable "subnet_id" {
  type        = string
  description = "Existing benchmark subnet in ap-guangzhou-6. This case does not own it."
  validation {
    condition     = can(regex("^subnet-[a-z0-9]+$", var.subnet_id))
    error_message = "A real subnet-* identifier is required."
  }
}

variable "benchmark_subnet_cidr" {
  type        = string
  description = "Actual CIDR of the approved dedicated IPv4 subnet."
  validation {
    condition     = can(cidrnetmask(var.benchmark_subnet_cidr)) && !endswith(var.benchmark_subnet_cidr, "/0")
    error_message = "A scoped IPv4 subnet CIDR is required."
  }
}

variable "management_ssh_cidr" {
  type        = string
  description = "One approved management IPv4 address in /32 notation."
  validation {
    condition     = can(cidrnetmask(var.management_ssh_cidr)) && endswith(var.management_ssh_cidr, "/32")
    error_message = "Management SSH is restricted to a single IPv4 /32."
  }
}

variable "ssh_public_key_path" {
  type        = string
  description = "A path to the bootstrap SSH public key; use an absolute path to the .pub file."
  validation {
    condition     = startswith(var.ssh_public_key_path, "/") && endswith(var.ssh_public_key_path, ".pub")
    error_message = "Provide an absolute path to a .pub file, never a private key."
  }
}

variable "cluster_os" {
  type        = string
  description = "TKE OS key confirmed for the approved Kubernetes version; deliberately has no default."
  validation {
    condition     = var.cluster_os == "tlinux3.1x86_64"
    error_message = "This case requires the confirmed TencentOS Server 3.1 TK4 public OS key."
  }
}

variable "bootstrap_image_id" {
  type        = string
  description = "Approved image for the S9 bootstrap/driver CVM."
  validation {
    condition     = can(regex("^img-[a-z0-9]+$", var.bootstrap_image_id))
    error_message = "A real bootstrap img-* identifier is required."
  }
}

variable "existing_qosagent_raw_values" {
  type        = string
  default     = null
  description = "Exact decoded DescribeAddon.RawValues for create-only migration. Do not use merged DescribeAddonValues. Leave null for a fresh install."
  validation {
    condition     = var.existing_qosagent_raw_values == null ? true : can(keys(jsondecode(var.existing_qosagent_raw_values)))
    error_message = "Retained QoSAgent values must be a JSON object string or null."
  }
}

variable "official_qosagent_version" {
  type        = string
  default     = null
  description = "Pin the supported TKE marketplace version for clean reproduction after the maintainer confirms the selected CXM/kernel/cgroup combination. Leave null for the create-only baseline migration."
  validation {
    condition     = var.official_qosagent_version == null ? true : can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.official_qosagent_version))
    error_message = "Supply a TKE Addon version in numeric major.minor.patch format, or leave it null for baseline migration."
  }
}

variable "extra_tags" {
  type        = map(string)
  description = "Operator-specific tags such as billing, supplied outside version control."
  validation {
    condition     = try(length(trimspace(var.extra_tags["billing"])) > 0, false)
    error_message = "Supply the approved billing tag in extra_tags.billing."
  }
}

variable "cluster_version" {
  type        = string
  default     = "1.34.1"
  description = "Case candidate for the cgroup v1 path; creation admission is checked before replacing nodes."
  validation {
    condition     = startswith(var.cluster_version, "1.34.")
    error_message = "This frozen case uses a confirmed 1.34 patch version; change the environment contract and plan before changing minors."
  }
}

variable "plain_node_os" {
  type        = string
  default     = "tlinux3.1x86_64"
  description = "Explicit public TK4 OS key for ordinary nodes; reject cgroup2/Server4 for this v1 case."
  validation {
    condition     = var.plain_node_os == "tlinux3.1x86_64"
    error_message = "This case's ordinary baseline requires the approved TencentOS 3.1 TK4 public OS key."
  }
}

variable "service_cidr" {
  type        = string
  description = "Approved /24 Service CIDR disjoint from the VPC and other cluster CIDRs."
  validation {
    condition     = can(cidrnetmask(var.service_cidr)) && endswith(var.service_cidr, "/24")
    error_message = "Supply a non-overlapping IPv4 /24 Service CIDR."
  }
}

variable "create_bootstrap" {
  type        = bool
  default     = true
  description = "Create a driver only for from-zero customer reproduction; false when reusing an existing driver."
}

variable "batch_tag" {
  type        = string
  description = "Distinct private attempt ownership tag; never reuse a historical batch for resource replacement."
}
variable "existing_control_plane_tags" {
  type        = map(string)
  default     = null
  description = "Exact tags of a retained cluster/CLB for create-only expansion; null for from-zero creation. New pools keep the new attempt tags."
}
