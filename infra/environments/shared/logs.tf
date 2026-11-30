# gitops#46 앱 로그 보관소(CloudWatch Logs). docs#58 결정: Fluent Bit → CloudWatch Logs, 앱 로그만, 보관 7일.
# - EKS를 지워도 7일 동안 로그를 찾을 수 있어야 하므로 EKS 스택이 아닌 계정 공통 shared 스택에 둔다.
#   (EKS 스택에 두면 EKS destroy 때 로그도 같이 지워진다.)
# - dev·prod는 한 그룹에 담고 로그 스트림 이름(네임스페이스_파드_컨테이너)으로 나눈다.
# - 쓰기 권한은 여기서 주지 않는다. EKS 스택의 Fluent Bit IRSA 역할(infra/environments/eks/logs.tf)이
#   이 이름 하나에만 쓴다. 이름을 바꾸면 그쪽 local.app_log_group_name도 같이 바꾼다.
# - Fluent Bit이 그룹을 만들거나 보관 기간을 바꾸지 않는다(auto_create_group off). 그룹·보관은 Terraform만 정한다.
resource "aws_cloudwatch_log_group" "app" {
  name              = "/${var.project_name}/eks/app"
  retention_in_days = 7
}
