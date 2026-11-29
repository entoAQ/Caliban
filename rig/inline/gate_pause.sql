-- Inline rig: photos only while the dryer gate feeds the line (decide.py
-- INLINE_DEFAULTS "gate_pause", loop.py gate_says). The gate quiet 4 min or
-- more, however long: no photo, no flash, no motion check; photos again
-- 2.5 min after it reopens. While it feeds the line, no motion check either.
-- The motion check comes back only when the bridge does not answer, so a
-- bridge that is down never blinds the rig. The keep-alive flash still fires
-- every 8 min during a pause, weekly shutdown included (Tim, 2026-11-29).
--
-- Tim, 2026-11-29: no gate, no product. 11-16 (a full chute all day, no
-- openings) was rework with the dryer off. Rework run that way gets no
-- readings with this on: switch it off for rework (below).
--
-- Why (gate export 11-08..11-22): photos taken while the gate had been quiet
-- 4-30 min were 15% of all photos (~330 flashes a day of ~2,300) and saw 10%
-- of the product, at ME% 4.6 against 4.3 -- a lot's ME% moves ~0.03 without
-- them; turns there are already held (gate_hold.sql). The product reaches
-- the chute ~3 min after the gate's first opening (p25 2.4).
--
-- Plant-server cost: the bridge reads the gate's last 45 min once a minute in
-- the first 30 min of a pause, every 3 min after that (a shutdown day: ~480),
-- and every ~3-4 min while running.
--
-- Run after gate_hold.sql, once this push has reached Ariel (it pulls main
-- within 5 min). The first reading after this switches it on.

update system_config
set value = (value::jsonb || '{"gate_pause": true}'::jsonb)::text
where key = 'inline_settings';

select value::jsonb ->> 'gate_pause' as gate_pause,
       value::jsonb ->> 'gate_resume_s' as resume_s,
       value::jsonb ->> 'gate_poll_s' as poll_s
from system_config where key = 'inline_settings';

-- Off again (rework with the dryer off, or the motion check alone). A paused
-- Ariel re-reads its settings each time it checks the gate (every 1-3 min),
-- so this lands within 3 min even mid-pause:
-- update system_config set value = (value::jsonb || '{"gate_pause": false}'::jsonb)::text
-- where key = 'inline_settings';
