# 게시 이미지의 EKS dev PR 자동 생성 (#14)

서비스 main push의 이미지 검사·ECR 게시가 성공하면 공용 `update-gitops.yml`을 호출합니다.
오늘 연결 대상은 recommend 한 곳입니다. auth/chat/content/ops/frontend는 입력 허용 목록과
공용 코드만 준비하며, 호출 연결과 App 키 배포는 별도 검토 후 진행합니다. ingest는 아직 허용하지 않습니다.

## 변경·승인 범위

- `environments/eks/dev/ureka-<service>.yaml`의 image repository를 확인하고 tag·digest 두 줄만 바꿉니다.
- **chat은 두 파일을 함께 바꿉니다.** API(`ureka-chat.yaml`)와 워커(`ureka-chat-worker.yaml`)가 같은 이미지를
  쓰므로 한 브랜치·한 PR·**한 커밋**에서 둘 다 갱신합니다. 두 파일의 현재 tag·digest 쌍이 서로 같지 않거나
  한쪽 repository·형식이 기대와 다르면 덮어쓰지 않고 거절합니다. 대상 파일 목록은 코드의 고정 상수이며
  나머지 서비스는 파일 하나입니다. chat은 커밋을 먼저 만든 뒤 그 커밋을 가리키는 브랜치를 만들므로 브랜치에
  한 파일만 써진 상태가 생기지 않습니다.
- 태그는 `sha-` + 소스 SHA 40자리, digest는 `sha256:` + 64자리 소문자 hex입니다.
  태그와 소스 SHA가 같아야 하며, 소스 repo·게시 run URL은 호출자 main push와 일치해야 합니다.
- kind·EC2·prod 파일과 레지스트리 주소는 바꾸지 않습니다. ECR URL·계정 정보는 이 흐름으로 전달하지 않습니다.
- main에 직접 커밋하거나 PR을 병합하지 않습니다. 승인 1명과 기존 CI·branch protection을 유지합니다.
  병합 후 EKS dev 확인 → prod 승격 PR → 사람이 prod Sync하는 흐름은 그대로입니다.
- 자동 브랜치: `auto/dev-image-<service>-<sha7>`. PR 본문에 커밋/게시 CI 링크, 새 tag/digest와
  main에서 읽은 이전 쌍을 기록합니다. main이 이미 같은 쌍이면 아무것도 만들지 않습니다.

공용 코드는 GitHub 호스트 러너의 Python 표준 라이브러리와 `gh`를 사용합니다.
추가 Python 패키지나 PR 생성용 외부 action은 쓰지 않습니다. 토큰 발급에는 SHA로 고정한
`actions/create-github-app-token` v3.4.0을 사용합니다. checkout도 SHA 고정이며, 호출자 코드나
PR head 대신 **ureka-gitops의 보호된 main 코드**만 실행합니다. 따라서 이 변경을 gitops main에
먼저 병합해야 합니다. 공용 workflow 버전은 호출자에서 전체 커밋 SHA로 고정합니다.

## 중복·실패·선후관계

정책은 **새 자동 PR을 만든 뒤 이전 자동 PR을 닫기**입니다. 같은 App 작성자, 같은 서비스,
같은 대상 저장소/main, 정해진 브랜치명과 본문 표식이 모두 맞는 PR만 닫습니다.
수동 PR이나 다른 서비스 PR은 건드리지 않고, 브랜치는 삭제하지 않습니다.
PR 생성 실패 시 이전 PR은 유지합니다. 닫기 실패는 오류로 드러내고, 재실행하면 정리합니다.

동일 입력은 같은 브랜치·PR을 재사용하며 기존 브랜치를 force push하거나 main으로 reset하지 않습니다.
브랜치 생성 직후 또는 이미지 커밋 후 응답이 유실된 경우도 같은 입력으로 재개할 수 있습니다.
chat은 기존 브랜치가 "현재 main 하나를 부모로 한 커밋 하나, 두 파일의 예상 내용, 변경 파일 정확히 두 개"일
때만 채택하며, 한 파일만 바뀐 브랜치 등 그 밖의 상태는 쓰기 없이 거절합니다. 이 검사는 내용·구조만 확인하므로
같은 내용을 사람이 같은 형태로 만든 브랜치는 구분하지 못합니다(승인 1명 정책이 그 경우의 통제입니다).
모든 서비스에서 브랜치 쓰기 뒤 PR 생성·이전 PR 닫기 전에 최종 브랜치 내용과 변경 파일을 다시 확인하고,
어긋나면 PR을 만들거나 닫지 않고 중단합니다. 수동으로 자동 브랜치를 편집했거나 다른 파일이 섞이면 중단합니다.
sha7이 충돌해도 덮어쓰지 않습니다.
자동 PR을 직접 편집하는 대신, 수정이 필요하면 별도 수동 PR을 사용하십시오.

서비스별 concurrency는 실행 중인 갱신을 취소하지 않습니다. GitHub concurrency는 실행 순서를
보장하지 않고 대기 실행을 교체할 수 있으므로, 저장된 dev/열린 자동 PR의 소스 커밋과 새 커밋을
GitHub compare API로 비교합니다. 늦게 끝난 과거 게시 작업은 건너뛰며, 갈라진 이력은 사람이
확인해야 합니다. 소스 커밋이 현재 main에 속하는지도 확인합니다. 이 흐름은 모든 게시 커밋을
순서대로 배포하는 큐가 아니라, 최신 후보 PR 하나를 제안하는 흐름입니다.

각 서비스는 자기 고정 저장소에서만 호출할 수 있으므로 한 서비스의 concurrency는 한 소스
저장소 안에서 동작합니다. GitHub의 concurrency는 저장소를 넘는 전역 잠금이 아닙니다.
다른 도구/수동 PR과의 모든 경합을 막지는 못하며, target main 변경을 발견하면 재실행을 요구합니다.
변경을 병합할 때 이전 버전으로 돌아가지 않는지도 검토하십시오. 자동 PR을 사람이 닫은 뒤
같은 입력으로 재실행하면 새 PR이 열릴 수 있으므로, 중단하려면 아래 스위치도 끄십시오.

## GitHub App을 쓰는 이유와 경계

공식 GitHub 문서에서는 `GITHUB_TOKEN`이 일으킨 대부분의 이벤트가 후속 workflow를 자동 실행하지
않도록 제한한다고 설명합니다. 현재 문서는 그 토큰으로 연/갱신한 PR의 opened/synchronize/reopened
이벤트가 **승인 대기 상태**의 CI를 만들 수 있다는 예외도 설명합니다. 따라서 “항상 CI가 전혀 생기지
않는다”고 단정하지 않습니다. App installation token을 사용하면 이러한 GITHUB_TOKEN 승인 대기
제약 없이 PR CI를 시작할 수 있습니다. 조직의 별도 승인·Actions 정책까지 우회하는 것은 아닙니다.

- [GitHub: Triggering a workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
- [공식 App 토큰 action v3.4.0 설명](https://github.com/actions/create-github-app-token/tree/f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc)
- [동일 버전의 owner/repositories/permissions 및 기본 revoke 정의](https://github.com/actions/create-github-app-token/blob/f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc/action.yml)

App은 gitops에만 설치하고 토큰도 그 저장소의 contents·pull-requests write만 요청합니다.
App 토큰은 action의 기본 post 처리로 폐기하며, 실패/강제 종료 때를 포함한 실제 동작은 첫 시험에서
확인합니다. 토큰은 환경 변수로만 gh에 넘기며 명령 인자·파일·출력에 넣지 않습니다. 원본 API 오류도
로그에 출력하지 않습니다. 소스 저장소 조회에는 그 저장소의 read-only GITHUB_TOKEN만 사용합니다.
추가 job에는 OIDC 권한이 없고 AWS에 접속하지 않습니다. 입력 digest의 ECR 존재·서명 확인을
독립 수행하는 구조는 아니며, 스캔 후 게시한 기존 publish job의 결과를 신뢰합니다.

**App 권한은 파일 경로 단위로 제한되지 않습니다.** 이 코드의 dev 경로 제한은 실행 코드의 통제이며,
App 개인키가 유출되거나 키를 가진 서비스의 main workflow가 악의적으로 바뀌면 같은 토큰 권한으로
다른 gitops 파일의 브랜치를 쓸 수 있습니다. 소스 main/.github 변경 리뷰, 키 접근 제한과 gitops main
보호가 필요합니다. App을 branch protection/ruleset의 bypass 주체로 등록하지 마십시오.
App의 CI 생성은 검토/승인/병합 권한을 자동화하는 근거가 아닙니다.

## 사용자가 직접 할 설정 (값을 문서·채팅에 붙이지 마십시오)

1. 조직 설정에서 GitHub App을 생성합니다. repository permissions는 **Contents: read/write,
   Pull requests: read/write**, 자동으로 필요한 Metadata read만 허용합니다. Actions·Workflows·
   Administration·Issues 쓰기나 조직 권한은 추가하지 않습니다. 이 구현은 webhook을 받지 않으므로
   webhook은 끕니다. 설치 대상은 **ureka-gitops 한 곳**만 선택합니다. bypass 등록은 하지 않습니다.
2. App 개인키를 생성하고 승인된 비밀 보관소에 보관합니다. 생성 파일을 저장소에 복사하거나 출력하지
   마십시오. 비밀은 GitHub Secrets UI/안전한 입력으로 직접 등록하고, 채팅/PR/문서에는 값 없이 완료만 기록합니다.
3. recommend 저장소의 Actions repository secrets에 `GITOPS_APP_ID`와 `GITOPS_APP_PRIVATE_KEY`를
   등록합니다. 공용 workflow의 APP_ID/APP_PRIVATE_KEY로 명시적으로 전달합니다. 개인 PAT는 만들지 않습니다.
   조직 secret을 쓰면 처음에는 recommend 한 곳만 사용하도록 접근 대상을 제한합니다.
4. gitops의 이 공용 코드/시험을 먼저 검토·병합합니다. recommend 호출자의 `uses:`를 해당 공용
   workflow가 포함된 **접근 가능한 승인 커밋 SHA**로 확인한 뒤 호출 변경을 검토·병합합니다.
   squash로 커밋 SHA가 바뀌면 호출자 SHA도 실제 승인 커밋으로 다시 고정하십시오.
   private/internal source에서 public gitops reusable workflow 호출이 조직 정책상 허용되는지 확인합니다.
5. recommend의 Actions repository variable `GITOPS_IMAGE_PR_ENABLED`를 `true`로 설정하면 연결됩니다.
   기본 미설정은 꺼짐입니다. 키/공용 코드 준비 전에는 켜지 마십시오. gitops CI에서 새 시험 step과
   Helm·보안 검사가 required check로 유지되는지, 승인 1명과 오래된 승인 무효화 규칙도 확인합니다.
6. 첫 시험은 recommend의 정상 main 병합/게시 한 번으로 진행합니다. 수동 workflow_dispatch는 게시 및
   갱신 대상이 아닙니다. ECR 게시 성공 → 갱신 job → 자동 PR의 **dev 두 줄만 변경**, 이전 쌍,
   소스/게시 링크, App 작성자, gitops CI 자동 시작을 확인합니다. 갱신 job만 같은 입력으로 재실행해 중복이
   생기지 않는지 확인하고, 다음 새 커밋 때 이전 자동 PR만 닫히는지도 확인합니다.
7. CI·diff를 검토하고 사람이 승인·병합한 뒤 dev 정상 동작을 확인합니다. prod 승격은 별도 PR로 진행합니다.
   source/image 검사 실패나 중복 처리 이상은 자동화를 끄고 기존 수동 이미지 갱신으로 복구합니다.

이 구현 작업에서는 App 생성·키 발급/등록·variable 변경·workflow 실행·PR 게시를 하지 않습니다.

## 끄기·되돌리기

recommend의 `GITOPS_IMAGE_PR_ENABLED`를 `false`로 바꾸거나 variable을 제거하면 **다음 호출부터**
멈춥니다. 이미 실행 중인 job은 별도로 취소해야 합니다. 긴급 키 유출이면 App private key를 폐기하고
새 키로 교체하거나 App 설치를 중단합니다. 기존 토큰/실행도 확인하십시오. 개인키 값을 로그로 확인하지 마십시오.

새 job 실패는 완료된 ECR 게시를 되돌리지 않습니다. 기존 publish 출력으로 사람이 dev 갱신 PR을
만들 수 있습니다. 이미 자동 PR을 병합했다면 그 PR을 revert하는 새 PR을 검토하고, 필요한 경우
prod도 기존 운영 절차로 별도 되돌립니다. 자동 병합·클러스터 명령은 이 도구에 없습니다.

## Actions 시간 추정과 미검증 사항

실측 전 추정으로 갱신 job은 게시당 Linux runner 약 **0.5~1분**(checkout·API 왕복)입니다.
동일한 수의 수동 PR을 대체한다면 기존 gitops PR/main CI 비용은 동일하며, 월 게시 100번이면
갱신 job 증가분은 약 **50~100분**입니다. 이전보다 많은 커밋을 PR로 만들면 gitops CI 실행 수도
늘어납니다. 예를 들어 PR CI가 건당 2~6분이면 추가 PR 100건은 별도로 약 200~600분입니다.
이 숫자는 보장치가 아니며 첫 recommend 시험 후 실제 jobs 시간·조직 사용량으로 교체해야 합니다.
요청서의 월 2,000분은 Linux 사용 시간의 계획용 기준으로만 사용하십시오. 현재 공식 문서는
포함 compute를 금액으로 표시하며, 공개 저장소의 표준 GitHub-hosted runner는 별도로 무료라고
설명합니다. 공개 gitops의 CI 시간을 비공개 서비스의 무료 사용량 차감과 단순 합산하지 마십시오.
호출자/조직의 실제 Usage 화면과 러너 종류로 확인하십시오.
[공식 Actions 과금 기준](https://docs.github.com/en/billing/concepts/product-billing/github-actions).

ECR 태그가 IMMUTABLE이므로 이 자동화의 멱등성을 시험하려고 전체 publish job을 다시 실행하면
기존 태그 push가 거절될 수 있습니다. 첫 시험은 갱신 job의 재실행과 PR 확인으로 분리하십시오.

GitHub App 설치 권한·source token의 private repo 비교 API·PR CI 자동 시작·조직의 Actions 제한·
네트워크 오류 응답·브랜치 보호와 실제 PR 멱등성은 모의 시험만으로 증명되지 않습니다.
로컬 단위 시험은 모든 GitHub 요청을 가짜로 처리하며 실환경 시험은 위 설정 뒤 사용자 승인으로 진행합니다.
