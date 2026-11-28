-- Inline rig: no turn of the destoner while the line runs dry or refills
-- (decide.py INLINE_DEFAULTS "gate_hold" and gate_hold_reason; the screen shows
-- « NE PAS RÉGLER »).
--
-- Before showing a turn, Ariel asks the dryer gate's openings of the last
-- 45 min through the Ignition bridge on Prosperos-island (ariel_gate_request,
-- sgsc-app database/2026-11-28-ignition-pull-gate.sql; historian tag 3296).
-- It holds the turn while the gate has been quiet 4-30 min, and for 6 min
-- after the opening that ends a stop of 10 min or more. No answer within 5 s:
-- the turn is shown as before.
--
-- Why (2026-11-28, gate export 11-08..11-22, 20 s photos):
-- * The gate opens every ~2.0 min while the dryer feeds the line; the chute
--   stays full ~4 min after its last opening, then thins (px 300k -> 245k at
--   4-5 min -> 130k at 8-10) and reads high (ME% 5.5 at 8-10 min); long
--   stops read low (DIMINUER 18-20% of readings vs 8%); the first 3 min
--   after a restart read 3.3.
-- * Replayed with this rule: 99 of 459 confirmed turns held, 83 of them in
--   the 10 min before a stop, during it, or in the 6 min after the restart;
--   16 of 265 turns in normal running held (6%).
-- * Quiet for more than 30 min, the gate is not what feeds the line
--   (11-08..11-12 and 11-16..11-17 ran for hours with a full chute and no
--   openings logged): normal rules then.
--
-- Run in this order:
--   1. sgsc-app database/2026-11-28-ignition-pull-gate.sql
--   2. the new ignition-bridge.mjs on Prosperos-island, restarted, and its
--      --check showing "Gate: OK"
--   3. this push reaching Ariel (it pulls main within 5 min)
--   4. this file.
-- Before 3, the key is ignored.

update system_config
set value = (value::jsonb || '{"gate_hold": true}'::jsonb)::text
where key = 'inline_settings';

select value::jsonb ->> 'gate_hold' as gate_hold,
       value::jsonb ->> 'gate_hold_after_s' as after_s,
       value::jsonb ->> 'gate_hold_max_s' as max_s,
       value::jsonb ->> 'gate_restart_hold_s' as restart_s
from system_config where key = 'inline_settings';

-- How it is doing (each held or released turn records mesures.porte):
-- select created_at, operator_instruction, mesures->'porte' from vision_band_estimates
--  where source = 'inline' and mesures ? 'porte' order by created_at desc limit 50;

-- Off again:
-- update system_config set value = (value::jsonb || '{"gate_hold": false}'::jsonb)::text
-- where key = 'inline_settings';
