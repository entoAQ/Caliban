-- Inline rig: shorter decision window and settle, a spike breaks through the
-- settle, no DIMINUER from a line running empty (decide.py INLINE_DEFAULTS
-- "settle_break", "window_gap_s", "decrease_min_cover"; screen.py drops a
-- pending DIMINUER once the readings are back up).
--
-- Why (2026-11-28, 20 s photos 11-13..11-28, replayed with the live rules):
-- * 11:55 DIMINUER came from a window of photos taken as the line emptied
--   (coverage 0.30 -> 0.02, then 7.6 min without a usable photo); it was
--   confirmed at 12:00:08 with the stream already at 6-9%, the 5-min settle
--   hid readings of 19-37%, and the AUGMENTER major came only at 12:07:29.
-- * No turn shows a step in ME% at any lag over 0-20 min, so the settle is
--   only the ~3 min the product takes to reach the camera.
-- * A trailing 4-7 min window predicts the next 5 min best (MAE 1.01);
--   10 min is as good on average but slower on spikes. Pooled totals beat
--   photo averages/medians; no other estimator is better against the lab.
-- * DIMINUER from thin or gappy windows went the wrong way 8% vs 4%.
-- Replay, current -> this: spike detection p90 4.5 -> 0.8 min, wrong-way
-- DIMINUER 6% -> 4%; cost ~29 -> 34 AUGMENTER a day.
--
-- Run AFTER the push has reached Ariel (it pulls main within 5 min);
-- before it, the new keys are ignored and only the window/settle change.

update system_config
set value = (value::jsonb || '{"decision_window_min": 7, "settle_min": 3,
                               "decision_min_readings": 6, "settle_break": true,
                               "window_gap_s": 120, "decrease_min_cover": 0.12}'::jsonb)::text
where key = 'inline_settings';

select value::jsonb ->> 'decision_window_min' as window_min,
       value::jsonb ->> 'settle_min' as settle_min,
       value::jsonb ->> 'decision_min_readings' as min_photos,
       value::jsonb ->> 'settle_break' as settle_break,
       value::jsonb ->> 'window_gap_s' as gap_s,
       value::jsonb ->> 'decrease_min_cover' as min_cover
from system_config where key = 'inline_settings';

-- Back to the rules before 2026-11-28:
-- update system_config set value = (value::jsonb || '{"decision_window_min": 10, "settle_min": 5,
--   "decision_min_readings": 8, "settle_break": false, "window_gap_s": 0, "decrease_min_cover": 0}'::jsonb)::text
-- where key = 'inline_settings';
