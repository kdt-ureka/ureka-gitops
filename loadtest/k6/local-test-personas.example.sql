-- 로컬 전용. k6 시험 계정에 페르소나를 chat_db에 직접 넣는 예시다. 공유 환경 DB에는 실행하지 않는다.
--
-- 왜 필요한가: 추천·채팅은 회원에게 자기 페르소나가 있어야 접수된다(없으면 404·400).
-- 페르소나 만들기(API-CHAT-005)는 LLM을 부르는데 로컬은 AI가 꺼져 있어 503이 난다. 그래서 로컬만 직접 넣는다.
-- 실제 AI가 있는 환경에서는 화면에서 추천 설정을 끝내거나 k6에 CREATE_PERSONA=1을 준다.
--
-- 먼저 local-test-accounts.example.sql 을 실행해 계정을 만든다. 그다음 (ureka-local/docker 에서):
--
--   # 1) auth_db에서 k6 계정의 (actor_id, user_id) 쌍을 읽는다
--   PAIRS=$(docker compose exec -T postgres psql -U ureka -d auth_db -At -c \
--     "SELECT string_agg(format('(%L::uuid,%L::uuid)', a.actor_id, a.user_id), ',') \
--      FROM auth.actors a JOIN auth.accounts c USING (user_id) WHERE c.username LIKE 'k6%'")
--   # 2) 입력 선택지에서 장르 ID 3개를 읽는다
--   GENRES=$(curl -s http://localhost:3000/api/content/v1/catalogs | python3 -c \
--     "import json,sys; print(json.dumps([g['id'] for g in json.load(sys.stdin)['data']['genres']][:3]))")
--   # 3) chat_db에 넣는다
--   docker compose exec -T postgres psql -U ureka -d chat_db -v pairs="$PAIRS" -v genres="$GENRES" \
--     < ../../ureka-gitops/loadtest/k6/local-test-personas.example.sql
--
-- 여러 번 실행해도 된다(이미 페르소나가 있는 계정은 건너뜀).

BEGIN;

CREATE TEMP TABLE k6_who (actor_id uuid, user_id uuid) ON COMMIT DROP;
INSERT INTO k6_who VALUES :pairs;

-- chat이 아는 사용자 목록. 보통은 첫 chat 요청 때 생기지만 페르소나보다 먼저 있어야 한다.
INSERT INTO chat.participants (actor_id, kind, user_id)
SELECT actor_id, 'MEMBER', user_id FROM k6_who
ON CONFLICT DO NOTHING;

INSERT INTO chat.personas (persona_id, owner_actor_id, owner_user_id, kind, display_name, definition)
SELECT gen_random_uuid(), w.actor_id, w.user_id, 'CUSTOM', 'k6 시험',
       jsonb_build_object(
           'name', 'k6 시험',
           'description', '부하 시험용 페르소나',
           'personaInstructions', '사용자의 취향에 맞는 작품을 추천한다.',
           'preferences', jsonb_build_object('genreIds', :'genres'::jsonb, 'ottProviderIds', '[]'::jsonb, 'eraIds', '[]'::jsonb))
FROM k6_who w
WHERE NOT EXISTS (SELECT 1 FROM chat.personas p WHERE p.owner_user_id = w.user_id);

COMMIT;

SELECT display_name, owner_user_id, created_at FROM chat.personas WHERE display_name = 'k6 시험' ORDER BY created_at;
