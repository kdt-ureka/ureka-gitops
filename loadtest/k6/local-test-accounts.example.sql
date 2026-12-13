-- 로컬 전용. k6 시험 계정을 auth_db에 직접 넣는 예시다.
-- EKS·EC2 등 공유 환경의 DB에는 실행하지 않는다(그쪽은 화면에서 가입한 계정을 받는다. README 참고).
--
-- 왜 SQL인가: 가입은 인증 메일과 봇 확인(Turnstile)을 거쳐야 해서 k6로 만들 수 없다.
-- 로그인이 되려면 표 3개에 줄이 있어야 한다: accounts(계정), user_roles(권한), actors(대화·한도의 주인 ID).
--
-- 실행 (ureka-local 도커, 관리자 계정 ureka):
--   cd ../ureka-local/docker
--   docker compose exec -T postgres psql -U ureka -d auth_db \
--     -v password="$K6_TEST_PASSWORD" < ../../ureka-gitops/loadtest/k6/local-test-accounts.example.sql
-- (postgres 서비스 이름이 다르면 `docker compose ps`로 확인한다)
--
-- 비밀번호는 파일에 쓰지 않고 -v password=... 로 받는다. 영문+숫자 10자 이상으로 준다.
-- 여러 번 실행해도 된다(이미 있으면 건너뜀).

\if :{?password}
\else
  \echo '비밀번호가 없다: -v password=... 를 준다'
  \quit
\endif

BEGIN;

-- 비밀번호 해시(bcrypt)를 DB에서 만들기 위한 확장. auth는 BCrypt로 비교한다.
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- k6user01~05: 정상 부하용, k6limit01: 한도 확인용
WITH wanted(username, nickname) AS (
    VALUES ('k6user01', 'k6user01'), ('k6user02', 'k6user02'), ('k6user03', 'k6user03'),
           ('k6user04', 'k6user04'), ('k6user05', 'k6user05'), ('k6limit01', 'k6limit01')
), added AS (
    INSERT INTO auth.accounts (user_id, email, password_hash, nickname, username, status, email_verified_at)
    SELECT gen_random_uuid(), username || '@example.com', crypt(:'password', gen_salt('bf', 10)),
           nickname, username, 'ACTIVE', CURRENT_TIMESTAMP
    FROM wanted
    ON CONFLICT DO NOTHING
    RETURNING user_id
), roles AS (
    INSERT INTO auth.user_roles (user_id, role)
    SELECT user_id, 'USER' FROM added
)
INSERT INTO auth.actors (actor_id, kind, user_id)
SELECT gen_random_uuid(), 'MEMBER', user_id FROM added;

COMMIT;

SELECT username, email, created_at FROM auth.accounts WHERE username LIKE 'k6%' ORDER BY username;

-- 지울 때 (accounts를 지우면 user_roles·actors도 같이 지워진다):
--   DELETE FROM auth.accounts WHERE username LIKE 'k6user%' OR username = 'k6limit01';
