-- Inline rig: a Teams card to Tim when Ariel's detector sees plastic, with
-- the piece shown and buttons to judge it (Tim, 2026-11-30).
--
-- Why: the MEO detector has a Plastique class (meo_detect.PLASTIQUE) since
-- meo-20261120-1645. Its boxes are recorded on each reading and nothing reads
-- them; on 11-29 and 11-30 it drew 8, scores 0.28-0.72, most of them real
-- white pieces. Plastic may never be fully automatic: this shows Tim each
-- piece as it is seen, and his answers say how far each score can be trusted
-- -- the levels below are guesses until there are a few dozen answers.
--
-- HOW
--   plastic_alerts            one row per Plastique box Ariel sends (score
--                             >= decide.PLASTIC_ALERT_MIN, at most
--                             PLASTIC_ALERT_MAX per reading): the box, its
--                             score, the stored photo, Ariel's enlarged crop
--                             (zoom_path), the card's small crop (thumb), and
--                             Tim's verdict once he gives one.
--   ariel_record_plastic()    what Ariel calls after recording a reading.
--                             Saves the boxes (a retry adds nothing) and
--                             sends a card for each new one -- at most 10 an
--                             hour, the rest saved with sent = false.
--   The card: the small crop embedded (no link to a photo in it), the score
--   and a level -- « Plastique probable » from 0.6, « à vérifier » below --
--   and four links to the plastic-verdict Edge Function (sgsc-app):
--   « Agrandir » (the enlarged crop) and Plastique / Pas plastique /
--   Incertain, which record the verdict. Each link carries an HMAC of the
--   alert id and the action, so a link can't be edited into another answer
--   or another alert. The last click wins: a wrong answer is fixed by
--   clicking another button.
--   Errors in sending are caught: a fault here never loses the saved box.
--
-- BEFORE RUNNING
--   1. A long random secret, e.g. in PowerShell:
--        -join ((48..57)+(97..102) | Get-Random -Count 40 | % {[char]$_})
--   2. Dashboard -> Integrations -> Vault -> « Add new secret »:
--        name  = plastic_verdict_secret      value = that secret
--   3. Dashboard -> Edge Functions -> Secrets:
--        PLASTIC_VERDICT_SECRET = the same secret
--   4. Deploy the plastic-verdict function (sgsc-app), « Verify JWT » OFF.
--   teams_tim_webhook_url is already in Vault (flash_alert.sql).
-- No secret -> boxes are still saved, no card is sent.
--
-- No policy is added (RLS on, none): only this function and the Edge
-- Function's service key touch the table. SGSC reading it later needs a
-- read policy then (sgsc-app's RLS rules).
--
-- Undo: DROP FUNCTION public.ariel_record_plastic(jsonb);
--       DROP TABLE public.plastic_alerts;

BEGIN;

CREATE TABLE IF NOT EXISTS public.plastic_alerts (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  created_at  timestamptz NOT NULL DEFAULT now(),
  reading_id  text NOT NULL CHECK (reading_id ~ '^IL-\d{8}-\d{6}$'),
  photo_k     smallint NOT NULL CHECK (photo_k BETWEEN 1 AND 99),   -- 1 = the reading's first photo
  box         jsonb NOT NULL,          -- [x0, y0, x1, y1], fractions of the photo
  score       real NOT NULL CHECK (score BETWEEN 0 AND 1),
  model       text,
  photo_path  text,                    -- the stored photo (vision-band-test-captures)
  zoom_path   text,                    -- Ariel's enlarged crop, box drawn
  thumb       text,                    -- the card's small crop, JPEG base64
  sent        boolean NOT NULL DEFAULT false,
  verdict     text CHECK (verdict IN ('plastique', 'pas_plastique', 'incertain')),
  verdict_at  timestamptz,
  UNIQUE (reading_id, photo_k, box)
);
ALTER TABLE public.plastic_alerts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.plastic_alerts FROM PUBLIC, anon, authenticated;

CREATE OR REPLACE FUNCTION public.ariel_record_plastic(p jsonb)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
declare
  v_reading text := p->>'reading_id';
  v_secret  text;
  v_hook    text;
  v_base    text := 'https://pzjsxzgojucqaippctjy.supabase.co/functions/v1/plastic-verdict';
  a         jsonb;
  v_id      bigint;
  v_k       int;
  v_score   real;
  v_photo   text;
  v_zoom    text;
  v_thumb   text;
  v_new     int := 0;
  v_links   jsonb;
  v_body    jsonb;
begin
  if v_reading is null or v_reading !~ '^IL-\d{8}-\d{6}$' then
    raise exception 'ariel_record_plastic: invalid reading id %', v_reading using errcode = '22023';
  end if;
  if jsonb_typeof(p->'alerts') <> 'array' or jsonb_array_length(p->'alerts') > 5 then
    raise exception 'ariel_record_plastic: alerts must be an array of at most 5' using errcode = '22023';
  end if;
  select decrypted_secret into v_secret from vault.decrypted_secrets where name = 'plastic_verdict_secret';
  select decrypted_secret into v_hook from vault.decrypted_secrets where name = 'teams_tim_webhook_url';

  for a in select * from jsonb_array_elements(p->'alerts') loop
    v_k := (a->>'k')::int;
    v_score := (a->>'score')::real;
    if jsonb_typeof(a->'box') <> 'array' or jsonb_array_length(a->'box') <> 4
       or exists (select 1 from jsonb_array_elements(a->'box') x
                  where jsonb_typeof(x) <> 'number' or x::text::numeric not between 0 and 1) then
      raise exception 'ariel_record_plastic: bad box %', a->'box' using errcode = '22023';
    end if;
    -- Only Ariel's own photos for this reading; anything else is dropped.
    v_photo := case when a->>'photo_path' like 'inline/' || v_reading || '%' then a->>'photo_path' end;
    v_zoom  := case when a->>'zoom_path' like 'inline/' || v_reading || '-pl%' then a->>'zoom_path' end;
    v_thumb := case when length(a->>'thumb') <= 40000 and a->>'thumb' ~ '^[A-Za-z0-9+/]+=*$' then a->>'thumb' end;

    v_id := null;   -- returning into leaves it as it was when the insert is skipped
    insert into public.plastic_alerts (reading_id, photo_k, box, score, model, photo_path, zoom_path, thumb)
    values (v_reading, v_k, a->'box', v_score, left(p->>'model', 60), v_photo, v_zoom, v_thumb)
    on conflict (reading_id, photo_k, box) do nothing
    returning id into v_id;
    if v_id is null then
      continue;   -- a retry: already saved (and sent, or not)
    end if;
    v_new := v_new + 1;

    if coalesce(v_secret, '') = '' or coalesce(v_hook, '') = ''
       or (select count(*) from public.plastic_alerts
            where sent and created_at > now() - interval '1 hour') >= 10 then
      continue;
    end if;

    begin
      select jsonb_object_agg(act, v_base || '?id=' || v_id || '&a=' || act || '&t='
                              || encode(extensions.hmac(v_id || ':' || act, v_secret, 'sha256'), 'hex'))
        into v_links
        from unnest(array['voir', 'oui', 'non', 'incertain']) act;
      v_body := jsonb_build_array(
        jsonb_build_object('type', 'TextBlock', 'size', 'Medium', 'weight', 'Bolder', 'wrap', true,
                           'color', case when v_score >= 0.6 then 'Attention' else 'Warning' end,
                           'text', case when v_score >= 0.6 then 'Plastique probable' else 'Plastique ? À vérifier' end
                                   || ' (score ' || to_char(v_score, 'FM0.00') || ')'),
        jsonb_build_object('type', 'TextBlock', 'wrap', true, 'spacing', 'None',
                           'text', 'Lecture ' || v_reading || ', photo ' || v_k
                                   || coalesce(', modèle ' || (p->>'model'), '')));
      if v_thumb is not null then
        v_body := v_body || jsonb_build_array(jsonb_build_object(
          'type', 'Image', 'size', 'Large', 'url', 'data:image/jpeg;base64,' || v_thumb,
          'selectAction', jsonb_build_object('type', 'Action.OpenUrl', 'url', v_links->>'voir')));
      end if;
      perform net.http_post(
        url     := v_hook,
        headers := '{"Content-Type": "application/json"}'::jsonb,
        body    := jsonb_build_object(
          'type', 'message',
          'attachments', jsonb_build_array(jsonb_build_object(
            'contentType', 'application/vnd.microsoft.card.adaptive',
            'content', jsonb_build_object(
              '$schema', 'http://adaptivecards.io/schemas/adaptive-card.json',
              'type', 'AdaptiveCard', 'version', '1.4',
              'body', v_body,
              'actions', jsonb_build_array(
                jsonb_build_object('type', 'Action.OpenUrl', 'title', 'Plastique ✓', 'url', v_links->>'oui'),
                jsonb_build_object('type', 'Action.OpenUrl', 'title', 'Pas plastique ✗', 'url', v_links->>'non'),
                jsonb_build_object('type', 'Action.OpenUrl', 'title', 'Incertain', 'url', v_links->>'incertain'),
                jsonb_build_object('type', 'Action.OpenUrl', 'title', 'Agrandir', 'url', v_links->>'voir')))))),
        timeout_milliseconds := 15000);
      update public.plastic_alerts set sent = true where id = v_id;
    exception when others then
      raise warning 'ariel_record_plastic: card for alert % not sent: %', v_id, sqlerrm;
    end;
  end loop;
  return v_new;
end;
$$;

REVOKE ALL ON FUNCTION public.ariel_record_plastic(jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.ariel_record_plastic(jsonb) TO ariel_rig;

COMMIT;
