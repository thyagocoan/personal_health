-- 0005 the health worker pauses and resumes the receiver's uploads (CONTAINER_PLATFORM.md 7.3
-- steps 4.1 and 4.9, lead carry-item N-5). CONT-07.
--
-- 0003 let phi_ops_health insert only 'restart' commands (source 'worker') for the receiver and
-- the dashboard. A restore into an empty system must also pause the receiver's uploads before it
-- closes the door and resume them after it opens it again (CONT-05: the receiver claims both and
-- the latest accepted one still applies after a restart). This widens the health worker's insert
-- policy to 'pause_uploads' and 'resume_uploads' for the receiver only. Everything else stays:
-- source 'worker' only, the dashboard only 'restart', service_command_action_service_check
-- (non-restart actions are receiver-only for every role) and the 60-second rate limit per service.

DROP POLICY service_command_health_insert ON ops.service_command;
CREATE POLICY service_command_health_insert ON ops.service_command
    FOR INSERT TO phi_ops_health
    WITH CHECK (source = 'worker' AND (
        (action = 'restart' AND service IN ('receiver', 'dashboard'))
        OR (action IN ('pause_uploads', 'resume_uploads') AND service = 'receiver')));
