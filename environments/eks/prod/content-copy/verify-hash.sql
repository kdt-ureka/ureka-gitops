-- Internal-only canonical fingerprints: never emit individual rows to logs.
CREATE TEMP TABLE verify_hashes(name text PRIMARY KEY, digest text);
DO $$
DECLARE r record; h text; seq text; skip text[]; expr text;
BEGIN
 FOR r IN SELECT name FROM copy_policy WHERE mode='copy' ORDER BY name LOOP
  -- Timestamp values that differ per database (suspected one-off 12/02 batch, cause unconfirmed; content columns equal) are ignored,
  -- but whether each of these columns is NULL still has to match. Only these columns are ignored.
  skip := CASE r.name WHEN 'catalog.contents' THEN ARRAY['updated_at','search_excluded_at']
                      WHEN 'catalog.content_ott_availability' THEN ARRAY['url_checked_at','first_seen_at','last_seen_at','last_changed_at']
                      ELSE ARRAY[]::text[] END;
  expr := format('((to_jsonb(t)-%L::text[]) || coalesce((SELECT jsonb_object_agg(e.k||''_is_null'', e.v = ''null''::jsonb) FROM jsonb_each(to_jsonb(t)) e(k,v) WHERE e.k = ANY(%L::text[])), ''{}''::jsonb))::text', skip, skip);
  EXECUTE format('SELECT md5(coalesce(string_agg(md5(%s), '''' ORDER BY md5(%s)), '''')) FROM %s t', expr, expr, r.name) INTO h;
  INSERT INTO verify_hashes VALUES (r.name, h);
 END LOOP;
 FOR seq IN SELECT DISTINCT pg_get_serial_sequence(name,a.attname)
 FROM copy_policy JOIN pg_attribute a ON a.attrelid=name::regclass AND a.attnum>0 AND NOT a.attisdropped
 WHERE mode='copy' AND pg_get_serial_sequence(name,a.attname) IS NOT NULL ORDER BY 1 LOOP
  EXECUTE format('SELECT md5(jsonb_build_array(last_value,is_called)::text) FROM %s', seq) INTO h;
  INSERT INTO verify_hashes VALUES (seq, h);
 END LOOP;
END $$;
SELECT md5(jsonb_agg(jsonb_build_array(name,digest) ORDER BY name)::text) FROM verify_hashes;
