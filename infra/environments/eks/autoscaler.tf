# Cluster Autoscaler IRSA. autoscaler_enabled=false(기본)이면 아무것도 만들지 않는다.
# 컨트롤러 설치는 Argo CD 쪽이고, 여기서는 역할과 권한만 둔다.
locals {
  autoscaler_count           = var.autoscaler_enabled ? 1 : 0
  autoscaler_service_account = "system:serviceaccount:kube-system:cluster-autoscaler"
}

resource "aws_iam_role" "autoscaler" {
  count = local.autoscaler_count
  name  = "${local.name}-cluster-autoscaler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.this.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = {
        "${local.oidc_host}:sub" = local.autoscaler_service_account
        "${local.oidc_host}:aud" = "sts.amazonaws.com"
      } }
    }]
  })
}

# 조회는 리소스 단위 제한이 없는 동작이다. 크기를 바꾸는 동작은 일반 노드 그룹의 ASG(EKS가 붙이는 태그)로만 좁힌다.
# 부하 시험용 그룹은 제외한다. 이번 시험은 증설만 하므로 인스턴스 종료 권한도 주지 않는다.
resource "aws_iam_role_policy" "autoscaler" {
  count = local.autoscaler_count
  name  = "cluster-autoscaler"
  role  = aws_iam_role.autoscaler[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "autoscaling:DescribeAutoScalingGroups",
          "autoscaling:DescribeAutoScalingInstances",
          "autoscaling:DescribeLaunchConfigurations",
          "autoscaling:DescribeScalingActivities",
          "autoscaling:DescribeTags",
          "ec2:DescribeImages",
          "ec2:DescribeInstanceTypes",
          "ec2:DescribeLaunchTemplateVersions",
          "ec2:GetInstanceTypesFromInstanceRequirements",
          "eks:DescribeNodegroup",
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "autoscaling:SetDesiredCapacity",
        ]
        Resource = "*"
        Condition = { StringEquals = {
          "aws:ResourceTag/k8s.io/cluster-autoscaler/enabled"       = "true"
          "aws:ResourceTag/k8s.io/cluster-autoscaler/${local.name}" = "owned"
          "aws:ResourceTag/eks:nodegroup-name"                      = aws_eks_node_group.this.node_group_name
        } }
      },
    ]
  })
}
