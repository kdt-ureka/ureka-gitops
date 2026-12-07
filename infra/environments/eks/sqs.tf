# gitops#53 chat SQS 큐와 DLQ(dev만). 사양은 docs#117 전환 계약과 chat#39 합의를 따른다.
# - dev만 만든다. prod는 DB 방식을 유지하므로 prod 큐는 없다.
# - 이 스택(EKS)에 두므로 EKS를 지울 때 같이 지워진다(큐에 남는 것은 시험 메시지뿐).
# - Standard 큐. 순서·정확히 한 번 전달을 가정하지 않고 앱이 중복을 막는다(docs#117).
# - 큐 URL·ARN에는 계정 ID가 들어간다. 출력은 이름만 하고, 앱 쪽 값은 등록 때 계정 ID로 조립한다(Git에 남기지 않음).
locals {
  chat_queue_name = "${local.name}-chat-dev"
  chat_dlq_name   = "${local.name}-chat-dev-dlq"
}

resource "aws_sqs_queue" "chat_dlq" {
  name                      = local.chat_dlq_name
  message_retention_seconds = 345600 # 4일
  sqs_managed_sse_enabled   = true   # SSE-SQS
}

resource "aws_sqs_queue" "chat" {
  name                       = local.chat_queue_name
  message_retention_seconds  = 3600 # 1시간: 응답 제한 시간이 지난 요청은 어차피 쓸모없다
  visibility_timeout_seconds = 30
  receive_wait_time_seconds  = 20 # long polling
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.chat_dlq.arn
    maxReceiveCount     = 3
  })
}

# DLQ는 본 큐 하나만 보낼 수 있다.
resource "aws_sqs_queue_redrive_allow_policy" "chat_dlq" {
  queue_url = aws_sqs_queue.chat_dlq.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.chat.arn]
  })
}

# 암호화되지 않은 연결(HTTP)을 거절한다. SDK는 기본이 HTTPS라 정상 동작에는 영향이 없다.
resource "aws_sqs_queue_policy" "chat_tls_only" {
  for_each  = { chat = aws_sqs_queue.chat, chat_dlq = aws_sqs_queue.chat_dlq }
  queue_url = each.value.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "sqs:*"
      Resource  = each.value.arn
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

# chat IRSA. API(보내기)와 worker(받기)를 서비스계정·역할로 나눈다(chat#39 합의, docs#117).
# - 신뢰는 dev 네임스페이스의 서비스계정 하나씩뿐이다(secrets.tf와 같은 꼴: sub·aud 고정, StringEquals만).
# - 권한은 본 큐 ARN 하나에만 준다. DLQ는 SQS가 옮기므로 앱 권한이 필요 없고, SSE-SQS라 kms 권한도 없다.
# - 서비스계정 이름은 Helm release 이름과 같다(gitops chart의 serviceAccount). 역할 ARN은 계정 ID가 들어가 Git에 쓰지 않는다.
locals {
  chat_irsa_namespace = "dev"
  chat_irsa_roles = {
    api = {
      service_account = "ureka-chat"
      actions         = ["sqs:SendMessage", "sqs:GetQueueAttributes"]
    }
    worker = {
      service_account = "ureka-chat-worker"
      actions         = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
    }
  }
}

resource "aws_iam_role" "chat_sqs" {
  for_each = local.chat_irsa_roles
  name     = "${local.name}-chat-sqs-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.this.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = {
        "${local.oidc_host}:sub" = "system:serviceaccount:${local.chat_irsa_namespace}:${each.value.service_account}"
        "${local.oidc_host}:aud" = "sts.amazonaws.com"
      } }
    }]
  })
}

resource "aws_iam_role_policy" "chat_sqs" {
  for_each = local.chat_irsa_roles
  name     = "chat-sqs-${each.key}"
  role     = aws_iam_role.chat_sqs[each.key].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ChatQueue${title(each.key)}Only"
      Effect   = "Allow"
      Action   = each.value.actions
      Resource = [aws_sqs_queue.chat.arn]
    }]
  })
}
