"""Only LH's own confirmed outputs can serve as implicit references."""
import json
import re
import time
from pathlib import Path

KEY = '_livinghello_continuation'
CID = '_livinghello_image_conversation'


def asset(service, row, maximum):
    try:
        path = Path(row.get('path') or '')
        folder = service.directory / 'generated_images'
        if (not path.is_absolute() or path.parent != folder or path.is_symlink()
                or folder.resolve(strict=True) != service.directory.resolve() / 'generated_images'
                or not re.fullmatch(r'image-[\w-]+\.(png|jpeg|webp|jpg)', path.name)
                or not path.is_file() or path.stat().st_mtime < time.time() - 7 * 86400):
            return None
        with path.open('rb') as stream:
            data = stream.read(maximum + 1)
        if len(data) <= maximum:
            from .guard_image_failure import NativeReplyError
            try:
                return service._check_image(data)
            except NativeReplyError:
                return None
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def bind(service, event, target, strict=False):
    state = dict(parent_image_id=target['request_id'],
                 root_image_id=target.get('root_image_id') or target['request_id'],
                 reference_required=bool(strict or target.get('reference_required') or target.get('use_reference')),
                 generation_mode='image_to_image')
    event.set_extra(KEY, state)
    return state


def restore(service, event, request_id):
    """Resolve the failed job, never the latest picture at scheduler wake-up."""
    scope = service.receipt_scope(event)
    if not request_id or not service.ledger:
        return True
    with service._connect() as db:
        result = db.execute("SELECT scope,status,payload FROM image_receipts WHERE request_id=?",
                            (request_id,)).fetchone()
    row = json.loads(result[2]) if result else {}
    pid = event.get_extra('livingemotion:promise_id')
    if result and (not scope or result[0] != scope or result[1] != 'failed'):
        # 同一承诺的失败回执可跨重启/重排恢复：作用域哈希会随人格版本等变化，
        # 但 promise_id 一致且状态为 failed 时仍属于同一任务，允许继续。
        if not (pid and row.get('promise_id') == pid and result[1] == 'failed'):
            return False
    if not row.get('parent_image_id'):
        return True
    cid = row.get('conversation_id')
    if (not pid or pid not in (row.get('handoff_promise_id'), row.get('promise_id'))
            or not cid or event.get_extra(CID) not in (None, '', cid)):
        return False
    event.set_extra(CID, cid)
    event.set_extra(KEY, {k: row[k] for k in ('parent_image_id', 'root_image_id', 'reference_required', 'generation_mode')})
    return True


def unsupported(exc, protocol):
    if getattr(exc, 'kind', '') != 'provider_error' or getattr(exc, 'failure_class', '') != 'provider_error':
        return False
    status = getattr(exc, 'status', 0)
    code = str(getattr(exc, 'code', '')).lower()
    if getattr(exc, 'error_type', '') in ('authentication_error', 'permission_error'):
        return False
    if status in (400, 404, 405, 415, 422) and code in {
            'image_input_not_supported', 'unsupported_image_input', 'unsupported_image_format',
            'image_edit_not_supported', 'image_edits_not_supported', 'unsupported_image_edit'}:
        return True
    return protocol != 'chat_images' and ((status == 405 and code in ('', 'method_not_allowed'))
                                          or (status == 404 and code in ('endpoint_not_found', 'unsupported_endpoint')))
