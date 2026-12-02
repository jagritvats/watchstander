output "cluster_name" {
  value = module.eks.cluster_name
}

output "region" {
  value = var.region
}

output "kubeconfig_command" {
  description = "Point kubectl at the demo cluster."
  value       = "aws eks update-kubeconfig --region ${var.region} --name ${module.eks.cluster_name}"
}

output "ecr_repositories" {
  value = { for k, r in aws_ecr_repository.images : k => r.repository_url }
}

output "ecr_registry" {
  description = "Registry host for docker login and image references (account and region come from the provider)."
  value       = split("/", aws_ecr_repository.images[var.images[0]].repository_url)[0]
}

output "vpc_id" {
  description = "Recorded by deploy/aws/demo.sh so teardown can check nothing is left inside it."
  value       = module.vpc.vpc_id
}
