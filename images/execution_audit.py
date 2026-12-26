"""Event-local observations only. Never authorize, send or retry from these facts."""
import json
import logging
from uuid import uuid4

KEY = "_livinghello_execution_audit_v1"
LOG = logging.getLogger(__name__)
STATES = {'deciding', 'prepared', 'running', 'sent', 'unknown', 'failed', 'cancelled', 'refused', 'quota'}
REASONS = {'disabled', 'refused', 'provider_error', 'relationship_unavailable', 'relationship_probability',
           'delivery_unknown', 'result_unknown', 'timeout', 'quota', 'invalid_prompt', 'task_cancelled',
           'text_delivery_timeout', 'reply_cancelled', 'feedback_draft_unavailable', 'send_interrupted'}


def classify(f):
    if f['delivery'] == 'sent':
        return 'delivered'
    if f['delivery'] == 'unknown':
        return 'delivery_unknown'
    if f['job'] == 'cancelled':
        return 'cancelled'
    if f['job'] in ('deciding', 'prepared', 'running') and not f['finished']:
        return 'pending'
    if f['finished'] or f['job'] in ('failed', 'unknown', 'quota', 'refused'):
        if f['api'] == 'success':
            return 'api_success_without_delivery'
        if f['api'] in ('running', 'unknown'):
            return 'api_result_unknown'
        if f['api'] == 'failed':
            return 'api_failed_after_ack' if f['ack_sent'] else 'api_failed'
        return 'preflight_' + f['job'] if f['job'] in ('quota', 'refused', 'failed') and not f['started'] else 'job_without_api_call'
    if f['api_calls']:
        return 'awaiting_result'
    if f['ack_sent'] and not f['tool_calls']:
        return 'ack_without_tool_call'
    if f['agent_done'] and f['tool_calls'] and not f['job_created']:
        return 'tool_called_without_job'
    if f['agent_done'] and f['hint'] == 'unknown' and f['intent'] == 'unknown':
        return 'conditional_intent_unresolved'
    if f['agent_done'] and not f['tool_calls'] and f['decision'] == 'accept':
        return 'accepted_image_without_tool' if f['intent'] == 'image' else 'accepted_no_image_tool_review'
    return 'observing'


def observe(event, phase):
    try:
        get = event.get_extra
        marker = get('livingemotion:request_decision') or {}
        data = marker.get('data') or {}
        job = get('_livinghello_image_job') or {}
        old = get(KEY) or {}
        if not (old or job or data or get('_livinghello_immediate_image')) and phase == 'agent_done':
            return
        f = dict(old) if old else dict(turn=uuid4().hex[:12], tool_calls=0, api_calls=0,
            ack_sent=False, ack_unconfirmed=False, api='not_observed', delivery='not_observed',
            job_created=False, quota_reserved=False, started=False, finished=False, agent_done=False,
            correction_attempted=False, intent='unknown', decision='unknown')
        if data.get('decision') in ('accept', 'refuse'):
            f['decision'] = 'hard_refuse' if data.get('strength') == 'hard' else data['decision']
        key = marker.get('key')
        if isinstance(key, str) and len(key) >= 12 and all(c in '0123456789abcdef' for c in key):
            f['gate_id'] = key[:12]
        f['hint'] = data.get('kind') if data.get('kind') in ('image','lookup','creation','task','promise','none','unknown') else 'other'
        f['tool_attached'] = bool(get('_livinghello_image_tool_attached'))
        if phase == 'tool':
            f['tool_calls'] += 1
        if phase == 'ack':
            f['ack_sent'] = True
        if phase in ('agent_done', 'started', 'finished', 'ack_unconfirmed'):
            f[phase] = True
        if f['tool_calls'] or get('_livinghello_immediate_image') or f['ack_sent']:
            f['intent'] = 'image'
        f['job_created'] |= bool(job)
        f['quota_reserved'] |= bool(job.get('reservation'))
        if job.get('status') in STATES:
            f['job'] = job['status']
        f.setdefault('job', 'none')
        reason = (get('_livinghello_image_failure') or {}).get('kind') or job.get('permission_reason') or job.get('preflight_reason')
        if reason:
            f['reason'] = reason if reason in REASONS else 'other'
        if phase == 'api_start':
            f['api_calls'] += 1
            f['api'] = 'running'
        elif phase in ('api_success', 'api_failed'):
            f['api'] = phase[4:]
        elif phase == 'finished' and f['api'] == 'running':
            f['api'] = 'unknown'
        if phase in ('sent', 'unknown', 'failed') and f['delivery'] != 'sent':
            f['delivery'] = phase
        f['phase'] = phase
        f['state'] = classify(f)
        f['refused_but_tool_called'] = f['decision'] in ('refuse', 'hard_refuse') and bool(f['tool_calls'])
        f['duplicate_execution_attempt'] = f['tool_calls'] > 1
        event.set_extra(KEY, f)
        LOG.info('[LH-image-audit] %s', json.dumps(f, separators=(',', ':')))
    except Exception:
        # Missing optional host metadata must never break a turn or disclose its content.
        LOG.debug('[LH-image-audit] snapshot unavailable')
