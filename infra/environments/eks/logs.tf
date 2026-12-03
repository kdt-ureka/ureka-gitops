# gitops#46 Fluent Bit IRSA. 앱 로그를 shared 스택의 로그 그룹 하나에만 쓴다.
# - 로그 그룹 자체는 shared 스택(infra/environments/shared/logs.tf)이 만든다. EKS를 지워도 로그가 7일 남게.
#   이 스택은 다른 스택 state를 읽지 않으므로 같은 이름 규칙으로 ARN을 만든다(shared를 먼저 apply).
# - 신뢰는 logging 네임스페이스의 fluent-bit 서비스계정 하나뿐이다(ESO·로드밸런서 컨트롤러와 같은 꼴).
#   노드는 hop limit 1이라 일반 Pod가 노드 역할을 못 쓰므로 IRSA가 유일한 경로다.
# - 그룹 만들기·보관 기간 바꾸기·지우기 권한은 주지 않는다. 스트림을 만들고 줄을 쓰는 것만.
# - Fluent Bit 설치 파일(네임스페이스·DaemonSet)은 다음 gitops PR이다. 역할 ARN은 로드밸런서 컨트롤러처럼
#   등록 때 넣고 Git에 계정 ID를 남기지 않는다.
locals {
  fluent_bit_namespace       = "logging"
  fluent_bit_service_account = "fluent-bit"
  app_log_group_name         = "/${var.project_name}/eks/app"
  app_log_group_arn          = "arn:aws:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group:${local.app_log_group_name}"
}

resource "aws_iam_role" "fluent_bit" {
  name = "${local.name}-fluent-bit"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.this.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = {
        "${local.oidc_host}:sub" = "system:serviceaccount:${local.fluent_bit_namespace}:${local.fluent_bit_service_account}"
        "${local.oidc_host}:aud" = "sts.amazonaws.com"
      } }
    }]
  })
}

resource "aws_iam_role_policy" "fluent_bit" {
  name = "write-app-logs"
  role = aws_iam_role.fluent_bit.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "WriteAppLogGroupOnly"
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"]
      Resource = ["${local.app_log_group_arn}:*"]
    }]
  })
}
