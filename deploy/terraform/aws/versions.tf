terraform {
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      project    = "watchstander"
      env        = var.env
      managed-by = "terraform"
      # Everything here is a short-lived demo: apply, record, destroy the same day.
      ttl = "destroy-after-demo"
    }
  }
}
