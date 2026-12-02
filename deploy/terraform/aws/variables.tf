variable "region" {
  description = "AWS region for the demo cluster."
  type        = string
  default     = "ap-south-1"
}

variable "env" {
  description = "Environment name, used in resource names and tags."
  type        = string
  default     = "demo"
}

variable "kubernetes_version" {
  description = "EKS control plane version."
  type        = string
  default     = "1.34"
}

variable "node_instance_types" {
  description = "Instance types for the managed node group (spot, so list several)."
  type        = list(string)
  default     = ["t3.large", "t3a.large", "m5.large"]
}

variable "node_count" {
  description = "Desired worker nodes. Two fit the shop, Kafka and the observability stack."
  type        = number
  default     = 2

  validation {
    condition     = var.node_count >= 1 && var.node_count <= 4
    error_message = "Keep the demo between 1 and 4 nodes."
  }
}

variable "admin_cidrs" {
  description = "CIDRs allowed to reach the public EKS API endpoint. Set to your own IP/32."
  type        = list(string)

  validation {
    condition     = length(var.admin_cidrs) > 0 && !contains(var.admin_cidrs, "0.0.0.0/0")
    error_message = "Give your own address range; the API endpoint is never open to the world."
  }
}

variable "images" {
  description = "ECR repositories to create, one per image the cluster runs."
  type        = list(string)
  default     = ["ledger-service", "settlement-worker", "pricing-api", "watchstander"]
}
