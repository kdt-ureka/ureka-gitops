# Entire file uses a mock AWS provider; command=apply changes only test memory, never AWS.
mock_provider "aws" {
  mock_resource "aws_launch_template" {
    defaults = { id = "lt-0123456789abcdef0", latest_version = 1 }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/test" }
  }
  mock_resource "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.ap-northeast-2.amazonaws.com/id/TEST" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:ap-northeast-2:123456789012:mock-queue", id = "https://sqs.ap-northeast-2.amazonaws.com/123456789012/mock-queue" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_vpc" {
    defaults = { id = "vpc-0123456789abcdef0" }
  }
  mock_data "aws_subnet" {
    defaults = { id = "subnet-0123456789abcdef0" }
  }
  mock_data "aws_route_table" {
    defaults = { id = "rtb-0123456789abcdef0" }
  }
  mock_resource "aws_eks_cluster" {
    defaults = {
      identity = [{ oidc = [{ issuer = "https://oidc.eks.ap-northeast-2.amazonaws.com/id/TEST" }] }]
    }
  }
}
variables {
  allowed_account_ids       = ["123456789012"]
  admin_role_arn            = "arn:aws:iam::123456789012:role/aws-reserved/sso.amazonaws.com/ap-northeast-2/AWSReservedSSO_Admin_test"
  admin_public_access_cidrs = ["192.0.2.1/32"]
  # Synthetic pins exercise the contract; these do not claim AWS availability.
  ami_release_version = "1.37.0-20261120"
  addon_versions = {
    vpc-cni            = "v1.22.3-eksbuild.1"
    coredns            = "v1.13.0-eksbuild.1"
    kube-proxy         = "v1.37.0-eksbuild.1"
    aws-ebs-csi-driver = "v1.60.0-eksbuild.1"
  }
}
run "private_nodes_and_restricted_api" {
  command = apply
  assert {
    condition     = aws_eks_cluster.this.vpc_config[0].endpoint_private_access && aws_eks_cluster.this.vpc_config[0].endpoint_public_access && toset(aws_eks_cluster.this.vpc_config[0].public_access_cidrs) == toset(["192.0.2.1/32"])
    error_message = "API must have private access plus only the admin CIDR."
  }
  assert {
    condition     = aws_eks_cluster.this.access_config[0].authentication_mode == "API" && !aws_eks_cluster.this.access_config[0].bootstrap_cluster_creator_admin_permissions && aws_eks_access_policy_association.admin.access_scope[0].type == "cluster"
    error_message = "Only explicit access entry grants administrator access."
  }
  assert {
    condition     = aws_eks_node_group.this.capacity_type == "ON_DEMAND" && aws_eks_node_group.this.scaling_config[0].desired_size == 2 && aws_eks_node_group.this.scaling_config[0].max_size == 3 && toset(aws_eks_node_group.this.subnet_ids) == toset([for az in var.availability_zones : data.aws_subnet.private[az].id])
    error_message = "Use two private on-demand nodes, maximum three."
  }
  assert {
    condition     = aws_route.private_internet.destination_cidr_block == "0.0.0.0/0" && aws_route.private_internet.nat_gateway_id == aws_nat_gateway.this.id && aws_nat_gateway.this.subnet_id == data.aws_subnet.nat.id
    error_message = "Temporary private default route must use this stack's public NAT."
  }
  assert {
    condition     = aws_launch_template.nodes.metadata_options[0].http_tokens == "required" && aws_launch_template.nodes.metadata_options[0].http_put_response_hop_limit == 1 && one(aws_launch_template.nodes.block_device_mappings).ebs[0].encrypted && one(aws_launch_template.nodes.block_device_mappings).ebs[0].delete_on_termination
    error_message = "Require IMDSv2, prevent normal Pod IMDS access, encrypt and delete root disk."
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.nodes_self.referenced_security_group_id == aws_security_group.nodes.id && aws_vpc_security_group_ingress_rule.control_to_nodes.referenced_security_group_id == aws_eks_cluster.this.vpc_config[0].cluster_security_group_id && aws_vpc_security_group_ingress_rule.control_https_to_nodes.referenced_security_group_id == aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
    error_message = "Node ingress must come exclusively from cluster/node SGs."
  }
}
run "iam_addons_logs_and_recreation" {
  command = apply
  assert {
    condition     = toset(keys(aws_iam_role_policy_attachment.nodes)) == toset(["AmazonEKSWorkerNodePolicy", "AmazonEC2ContainerRegistryPullOnly"])
    error_message = "No node CNI, EBS, secrets, or SSM policy."
  }
  assert {
    condition = alltrue([for k, role in aws_iam_role.addon :
      jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:sub"] == local.addon_service_accounts[k] &&
      jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:aud"] == "sts.amazonaws.com"
    ])
    error_message = "Each IRSA trust must match the exact service account and STS audience."
  }
  assert {
    condition     = jsondecode(aws_eks_addon.cni.configuration_values).enableNetworkPolicy == "true" && aws_eks_addon.cni.service_account_role_arn == aws_iam_role.addon["cni"].arn && aws_eks_addon.runtime["aws-ebs-csi-driver"].service_account_role_arn == aws_iam_role.addon["ebs"].arn
    error_message = "Enable CNI NetworkPolicy and separate CNI/EBS IRSA."
  }
  assert {
    condition     = aws_eks_addon.cni.addon_version == var.addon_versions.vpc-cni && alltrue([for k, a in aws_eks_addon.runtime : a.addon_version == var.addon_versions[k]]) && aws_eks_node_group.this.release_version == var.ami_release_version
    error_message = "Add-on and AMI releases must remain pinned."
  }
  assert {
    condition     = aws_eks_cluster.this.upgrade_policy[0].support_type == "STANDARD" && !aws_eks_cluster.this.deletion_protection && toset(aws_eks_cluster.this.enabled_cluster_log_types) == toset(["audit"]) && aws_cloudwatch_log_group.cluster.retention_in_days == 7
    error_message = "Use standard support, audit only, seven-day retention, no destroy protection."
  }
}
run "eso_readers_are_environment_scoped" {
  command = apply
  assert {
    condition     = toset(keys(aws_iam_role.eso_reader)) == toset(["dev", "prod"]) && toset(keys(aws_iam_role_policy.eso_reader)) == toset(["dev", "prod"])
    error_message = "Exactly one ESO reader role per environment."
  }
  assert {
    condition = alltrue([for env, role in aws_iam_role.eso_reader :
      length(jsondecode(role.assume_role_policy).Statement) == 1 &&
      jsondecode(role.assume_role_policy).Statement[0].Action == "sts:AssumeRoleWithWebIdentity" &&
      jsondecode(role.assume_role_policy).Statement[0].Principal.Federated == aws_iam_openid_connect_provider.this.arn &&
      jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:sub"] == "system:serviceaccount:${env}:ureka-secrets-reader" &&
      jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:aud"] == "sts.amazonaws.com" &&
      length(keys(jsondecode(role.assume_role_policy).Statement[0].Condition)) == 1
    ])
    error_message = "ESO reader trust must be exactly <env>:ureka-secrets-reader with the STS audience (StringEquals only)."
  }
  assert {
    condition = alltrue([for env, p in aws_iam_role_policy.eso_reader :
      length(jsondecode(p.policy).Statement) == 1 &&
      jsondecode(p.policy).Statement[0].Effect == "Allow" &&
      jsondecode(p.policy).Statement[0].Action == ["secretsmanager:GetSecretValue"] &&
      jsondecode(p.policy).Statement[0].Resource == ["arn:aws:secretsmanager:ap-northeast-2:123456789012:secret:ureka/eks/${env}/*"]
    ])
    error_message = "ESO reader may only GetSecretValue under its own ureka/eks/<env>/ path."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.eso_reader["dev"].policy).Statement[0].Resource != jsondecode(aws_iam_role_policy.eso_reader["prod"].policy).Statement[0].Resource
    error_message = "dev and prod readers must not share a secret path."
  }
}
run "rejects_world_open_api" {
  command = plan
  variables { admin_public_access_cidrs = ["0.0.0.0/0"] }
  expect_failures = [var.admin_public_access_cidrs]
}
run "rejects_empty_admin_cidrs" {
  command = plan
  variables { admin_public_access_cidrs = [] }
  expect_failures = [var.admin_public_access_cidrs]
}
run "rejects_session_arn" {
  command = plan
  variables { admin_role_arn = "arn:aws:sts::123456789012:assumed-role/Admin/session" }
  expect_failures = [var.admin_role_arn]
}
run "rejects_duplicate_azs" {
  command = plan
  variables { availability_zones = ["ap-northeast-2a", "ap-northeast-2a"] }
  expect_failures = [var.availability_zones]
}
run "rejects_unbounded_nodes" {
  command = plan
  variables { desired_nodes = 4 }
  expect_failures = [var.desired_nodes]
}
run "rejects_unpinned_ami" {
  command = plan
  variables { ami_release_version = "latest" }
  expect_failures = [var.ami_release_version]
}
run "rejects_unpinned_addon" {
  command = plan
  variables {
    addon_versions = {
      vpc-cni            = "latest"
      coredns            = "v1.13.0-eksbuild.1"
      kube-proxy         = "v1.37.0-eksbuild.1"
      aws-ebs-csi-driver = "v1.60.0-eksbuild.1"
    }
  }
  expect_failures = [var.addon_versions]
}
run "rejects_bad_account" {
  command = plan
  variables { allowed_account_ids = ["invalid"] }
  expect_failures = [var.allowed_account_ids]
}
run "fluent_bit_writes_only_app_log_group" {
  command = apply
  assert {
    condition = (
      length(jsondecode(aws_iam_role.fluent_bit.assume_role_policy).Statement) == 1 &&
      jsondecode(aws_iam_role.fluent_bit.assume_role_policy).Statement[0].Action == "sts:AssumeRoleWithWebIdentity" &&
      jsondecode(aws_iam_role.fluent_bit.assume_role_policy).Statement[0].Principal.Federated == aws_iam_openid_connect_provider.this.arn &&
      jsondecode(aws_iam_role.fluent_bit.assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:sub"] == "system:serviceaccount:logging:fluent-bit" &&
      jsondecode(aws_iam_role.fluent_bit.assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:aud"] == "sts.amazonaws.com" &&
      length(keys(jsondecode(aws_iam_role.fluent_bit.assume_role_policy).Statement[0].Condition)) == 1
    )
    error_message = "Fluent Bit trust must be exactly logging:fluent-bit with the STS audience (StringEquals only)."
  }
  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.fluent_bit.policy).Statement) == 1 &&
      jsondecode(aws_iam_role_policy.fluent_bit.policy).Statement[0].Effect == "Allow" &&
      toset(jsondecode(aws_iam_role_policy.fluent_bit.policy).Statement[0].Action) == toset(["logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"]) &&
      jsondecode(aws_iam_role_policy.fluent_bit.policy).Statement[0].Resource == ["arn:aws:logs:ap-northeast-2:123456789012:log-group:/ureka/eks/app:*"]
    )
    error_message = "Fluent Bit may only create streams and put events in /ureka/eks/app (no group create, retention or delete)."
  }
}
run "chat_queue_matches_contract_and_irsa_is_least_privilege" {
  command = apply
  assert {
    condition = (
      aws_sqs_queue.chat.name == "ureka-eks-chat-dev" && aws_sqs_queue.chat_dlq.name == "ureka-eks-chat-dev-dlq" &&
      aws_sqs_queue.chat.receive_wait_time_seconds == 20 && aws_sqs_queue.chat.visibility_timeout_seconds == 30 &&
      aws_sqs_queue.chat.message_retention_seconds == 3600 && aws_sqs_queue.chat_dlq.message_retention_seconds == 345600 &&
      aws_sqs_queue.chat.sqs_managed_sse_enabled && aws_sqs_queue.chat_dlq.sqs_managed_sse_enabled &&
      aws_sqs_queue.chat.fifo_queue != true && jsondecode(aws_sqs_queue.chat.redrive_policy).maxReceiveCount == 3 &&
      jsondecode(aws_sqs_queue.chat.redrive_policy).deadLetterTargetArn == aws_sqs_queue.chat_dlq.arn
    )
    error_message = "Chat queue must match docs#117: Standard, wait 20s, visibility 30s, retention 1h/4d, SSE-SQS, DLQ after 3 receives."
  }
  assert {
    condition = (
      toset(keys(aws_iam_role.chat_sqs)) == toset(["api", "worker"]) &&
      jsondecode(aws_iam_role.chat_sqs["api"].assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:sub"] == "system:serviceaccount:dev:ureka-chat" &&
      jsondecode(aws_iam_role.chat_sqs["worker"].assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:sub"] == "system:serviceaccount:dev:ureka-chat-worker" &&
      alltrue([for r in aws_iam_role.chat_sqs :
        length(jsondecode(r.assume_role_policy).Statement) == 1 &&
        jsondecode(r.assume_role_policy).Statement[0].Action == "sts:AssumeRoleWithWebIdentity" &&
        jsondecode(r.assume_role_policy).Statement[0].Principal.Federated == aws_iam_openid_connect_provider.this.arn &&
        jsondecode(r.assume_role_policy).Statement[0].Condition.StringEquals["${local.oidc_host}:aud"] == "sts.amazonaws.com" &&
        length(keys(jsondecode(r.assume_role_policy).Statement[0].Condition)) == 1
      ])
    )
    error_message = "Chat SQS trust must be exactly dev:ureka-chat (api) and dev:ureka-chat-worker (worker) with the STS audience (StringEquals only)."
  }
  assert {
    condition = (
      toset(jsondecode(aws_iam_role_policy.chat_sqs["api"].policy).Statement[0].Action) == toset(["sqs:SendMessage", "sqs:GetQueueAttributes"]) &&
      toset(jsondecode(aws_iam_role_policy.chat_sqs["worker"].policy).Statement[0].Action) == toset(["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]) &&
      alltrue([for p in aws_iam_role_policy.chat_sqs :
        length(jsondecode(p.policy).Statement) == 1 &&
        jsondecode(p.policy).Statement[0].Effect == "Allow" &&
        jsondecode(p.policy).Statement[0].Resource == [aws_sqs_queue.chat.arn]
      ])
    )
    error_message = "API may only SendMessage/GetQueueAttributes and worker only Receive/Delete/ChangeVisibility/GetQueueAttributes, on the main queue ARN only (no DLQ, no wildcard)."
  }
}
run "metrics_server_is_opt_in" {
  command = plan
  assert {
    condition     = !contains(keys(aws_eks_addon.runtime), "metrics-server")
    error_message = "metrics-server must not be installed unless a version is pinned."
  }
}
run "metrics_server_installs_with_pinned_version" {
  command = plan
  variables {
    addon_versions = {
      vpc-cni            = "v1.22.3-eksbuild.1"
      coredns            = "v1.13.0-eksbuild.1"
      kube-proxy         = "v1.37.0-eksbuild.1"
      aws-ebs-csi-driver = "v1.60.0-eksbuild.1"
      metrics-server     = "v0.8.0-eksbuild.1"
    }
  }
  assert {
    condition     = aws_eks_addon.runtime["metrics-server"].addon_version == "v0.8.0-eksbuild.1"
    error_message = "metrics-server must use the pinned version."
  }
}

run "no_loadtest_node_by_default" {
  command = plan
  assert {
    condition     = length(aws_eks_node_group.loadtest) == 0
    error_message = "The load test node group must be opt-in."
  }
}
run "loadtest_node_is_isolated_spot" {
  command = plan
  variables {
    loadtest_nodes = 1
  }
  assert {
    condition     = aws_eks_node_group.loadtest[0].capacity_type == "SPOT" && aws_eks_node_group.loadtest[0].scaling_config[0].desired_size == 1 && aws_eks_node_group.loadtest[0].scaling_config[0].max_size == 1
    error_message = "Use at most one spot node for load generation."
  }
  assert {
    condition     = aws_eks_node_group.loadtest[0].labels["ureka.io/pool"] == "loadtest" && one(aws_eks_node_group.loadtest[0].taint).effect == "NO_SCHEDULE" && one(aws_eks_node_group.loadtest[0].taint).value == "loadtest"
    error_message = "Label and taint must match the k6 Job."
  }
}
run "loadtest_group_stays_with_no_node" {
  command = plan
  variables {
    loadtest_nodes = 0
  }
  assert {
    condition     = length(aws_eks_node_group.loadtest) == 1 && aws_eks_node_group.loadtest[0].scaling_config[0].desired_size == 0
    error_message = "Zero keeps the group so that scaling down is an update, not a delete."
  }
}
run "loadtest_node_count_is_bounded" {
  command = plan
  variables {
    loadtest_nodes = 2
  }
  expect_failures = [var.loadtest_nodes]
}

run "autoscaler_off_by_default" {
  command = plan
  assert {
    condition     = length(aws_iam_role.autoscaler) == 0 && length(aws_iam_role_policy.autoscaler) == 0 && aws_eks_node_group.this.scaling_config[0].max_size == 3
    error_message = "Without the switch there is no autoscaler role and the node maximum stays 3."
  }
}

run "autoscaler_enabled" {
  command = apply
  variables { autoscaler_enabled = true }
  assert {
    condition     = aws_eks_node_group.this.scaling_config[0].max_size == 4 && aws_eks_node_group.this.scaling_config[0].desired_size == 2
    error_message = "The switch raises only the maximum; the starting size is unchanged."
  }
  assert {
    condition     = jsondecode(aws_iam_role.autoscaler[0].assume_role_policy).Statement[0].Condition.StringEquals["oidc.eks.ap-northeast-2.amazonaws.com/id/TEST:sub"] == "system:serviceaccount:kube-system:cluster-autoscaler"
    error_message = "Autoscaler role trusts only its own ServiceAccount."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.autoscaler[0].policy).Statement[1].Condition.StringEquals == {
      "aws:ResourceTag/eks:nodegroup-name"                  = "ureka-eks-general"
      "aws:ResourceTag/k8s.io/cluster-autoscaler/enabled"   = "true"
      "aws:ResourceTag/k8s.io/cluster-autoscaler/ureka-eks" = "owned"
    } && toset(jsondecode(aws_iam_role_policy.autoscaler[0].policy).Statement[1].Action) == toset(["autoscaling:SetDesiredCapacity"])
    error_message = "Size changes are limited to the general node group."
  }
}

run "fixed_three_without_autoscaler" {
  command = plan
  variables {
    desired_nodes      = 3
    autoscaler_enabled = false
  }
  assert {
    condition     = aws_eks_node_group.this.scaling_config[0].desired_size == 3 && aws_eks_node_group.this.scaling_config[0].max_size == 3 && length(aws_iam_role.autoscaler) == 0
    error_message = "The existing fixed-three path must remain available."
  }
}
