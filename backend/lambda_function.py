import base64
import json
import os
import re
import uuid
import boto3
from botocore.config import Config
from urllib.parse import unquote

from services import ally_service, document_service, file_validation, url_service, viewer_service

REGION = os.environ.get('AWS_DEFAULT_REGION', 'us-east-1')
S3_BUCKET = os.environ.get('ALLY_DOCS_BUCKET') or os.environ.get('S3_BUCKET_NAME') or ''

s3_client = boto3.client(
    's3',
    region_name=REGION,
    endpoint_url=f'https://s3.{REGION}.amazonaws.com',
    config=Config(signature_version='s3v4', s3={'addressing_style': 'virtual'}),
)

CORS_HEADERS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, PUT, DELETE, OPTIONS',
    'Access-Control-Allow-Headers': '*',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
}


import uuid as _uuid

_CURRENT_TRACE_ID = ''


def _init_request_trace(event: dict, context) -> str:
    global _CURRENT_TRACE_ID
    from datetime import datetime, timezone
    hdrs = {str(k).lower(): str(v) for k, v in ((event or {}).get('headers') or {}).items()}
    incoming = (hdrs.get('x-trace-id') or '').strip()
    aws_id = str(getattr(context, 'aws_request_id', '') or '').strip().replace('-', '')
    suffix = (aws_id[:6] if aws_id else _uuid.uuid4().hex[:6]).upper()
    _CURRENT_TRACE_ID = incoming or f"ALLY-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{suffix}"
    return _CURRENT_TRACE_ID


def _json_response(status_code: int, payload: dict) -> dict:
    body_obj = dict(payload) if isinstance(payload, dict) else payload
    trace_id = (body_obj.get('trace_id') if isinstance(body_obj, dict) else None) or _CURRENT_TRACE_ID or _uuid.uuid4().hex[:12].upper()
    if isinstance(body_obj, dict) and not body_obj.get('trace_id'):
        body_obj['trace_id'] = trace_id
    print(f"[TRACE] trace_id={trace_id} status={status_code}")
    return {
        'statusCode': status_code,
        'headers': {
            **CORS_HEADERS,
            'Access-Control-Expose-Headers': 'X-Trace-Id',
            'X-Trace-Id': str(trace_id),
            'Content-Type': 'application/json',
        },
        'body': json.dumps(body_obj),
    }


def _read_s3_bytes(key: str) -> bytes:
    if not S3_BUCKET or not key:
        raise ValueError('S3 storage is not configured')
    obj = s3_client.get_object(Bucket=S3_BUCKET, Key=key)
    return obj['Body'].read()


try:
    from services.enterprise_security import enforce_payload_and_ip_guard, install_bedrock_guardrail_hook
    install_bedrock_guardrail_hook()
except Exception:
    enforce_payload_and_ip_guard = None


def lambda_handler(event, context):
    _init_request_trace(event, context)
    method = (
        event.get('requestContext', {}).get('http', {}).get('method')
        or event.get('httpMethod')
        or 'GET'
    ).upper()

    raw_path = (
        event.get('requestContext', {}).get('http', {}).get('path')
        or event.get('rawPath')
        or event.get('path')
        or '/'
    )

    if method == 'OPTIONS':
        return {'statusCode': 200, 'headers': CORS_HEADERS, 'body': ''}

    if method == 'POST' and enforce_payload_and_ip_guard is not None:
        _src_ip = (event.get('requestContext') or {}).get('http', {}).get('sourceIp') or 'unknown'
        _raw_len = len(event.get('body') or '')
        _hdrs = {str(k).lower(): str(v).lower() for k, v in (event.get('headers') or {}).items()}
        _raw_body = event.get('body') or ''
        _is_file_req = (
            'multipart/form-data' in _hdrs.get('content-type', '')
            or bool(event.get('isBase64Encoded'))
            or any(k in _raw_body for k in ('"file_content_base64"', '"file_content_b64"', '"image_b64"', '"file_b64"', '"files"', '"documents"', '"content_base64"', '"extracted_text"', '"s3_key"', '"data:image/', '"content_b64"', '"file_name"', '"file"'))
        )
        _max_chars = 25_000_000 if _is_file_req else 60_000
        _ip_guard_rej = enforce_payload_and_ip_guard(_src_ip, _raw_len, max_chars=_max_chars)
        if _ip_guard_rej:
            return _json_response(_ip_guard_rej.get('status_code', 429), {
                'type': 'chat',
                'rejected': True,
                'message': _ip_guard_rej['message'],
                'guardrails': {'status': 'BLOCKED', 'triggered_rule': _ip_guard_rej['reason']},
            })

    if method == 'GET' and raw_path in ('/api/health', '/health', '/', ''):
        return _json_response(200, {'status': 'healthy', 'service': 'ALLY WEB ACCESSIBILITY COACH'})

    if method == 'GET' and raw_path == '/api/view-document':
        qs = event.get('queryStringParameters') or {}
        s3_key = unquote(qs.get('s3_key', ''))
        file_name = qs.get('file_name') or (s3_key.split('/')[-1] if s3_key else 'content.html')
        try:
            raw = _read_s3_bytes(s3_key)
            text = document_service.extract_document_text(raw, file_name)
            return _json_response(200, {
                'file_name': file_name,
                'extracted_text': text,
                'viewer_html': viewer_service.build_viewer_html(file_name, text),
            })
        except Exception as exc:
            return _json_response(400, {'detail': str(exc)})

    body = {}
    raw_body = event.get('body') or ''
    if raw_body:
        if event.get('isBase64Encoded'):
            raw_body = base64.b64decode(raw_body).decode('utf-8', errors='replace')
        try:
            body = json.loads(raw_body)
        except Exception:
            body = {}

    if method == 'POST' and raw_path == '/api/get-upload-url':
        if not S3_BUCKET:
            return _json_response(500, {'detail': 'Upload bucket not configured'})
        file_name = body.get('file_name') or 'content.html'
        content_type = body.get('content_type') or 'application/octet-stream'
        safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', file_name)
        key = f'uploads/{uuid.uuid4().hex}_{safe_name}'
        upload_url = s3_client.generate_presigned_url(
            'put_object',
            Params={'Bucket': S3_BUCKET, 'Key': key, 'ContentType': content_type},
            ExpiresIn=300,
        )
        return _json_response(200, {'upload_url': upload_url, 's3_key': key, 'file_name': safe_name})

    if method == 'POST' and raw_path in ('/api/review', '/api/chat', '/api/analyze', '/api/message'):
        try:
            fname = body.get('file_name') or ''
            raw_bytes = b''
            has_upload = bool(fname) or ('file_content_base64' in body) or bool(body.get('s3_key'))
            if body.get('file_content_base64'):
                payload = str(body['file_content_base64']).split(',', 1)[-1]
                raw_bytes = base64.b64decode(payload)
            elif body.get('s3_key'):
                raw_bytes = _read_s3_bytes(body['s3_key'])
                fname = fname or body['s3_key'].split('/')[-1]

            if has_upload:
                pre_rej = file_validation.validate_file_pre_extract(fname or 'uploaded_file', raw_bytes)
                if pre_rej:
                    return _json_response(200, {
                        'type': 'chat',
                        'message': pre_rej['message'],
                        'rejected': True,
                        'rejection_details': pre_rej,
                        'file_name': fname,
                    })

            doc_text = document_service.extract_document_text(raw_bytes, fname or 'content.html') if raw_bytes else ''
            if has_upload:
                post_rej = file_validation.validate_file_post_extract(fname or 'uploaded_file', raw_bytes, doc_text)
                if post_rej:
                    return _json_response(200, {
                        'type': 'chat',
                        'message': post_rej['message'],
                        'rejected': True,
                        'rejection_details': post_rej,
                        'file_name': fname,
                    })
            source_url = ''
            if not has_upload:
                url_doc, url_rej = url_service.resolve_url_document(
                    user_message=body.get('message') or '',
                    explicit_url=body.get('url') or '',
                )
                if url_rej:
                    return _json_response(200, url_rej)
                if url_doc:
                    doc_text = url_doc['extracted_text']
                    fname = url_doc['file_name']
                    raw_bytes = url_doc['raw_bytes']
                    source_url = url_doc['url']

            result = ally_service.review_or_chat(
                user_message=body.get('message') or '',
                history=body.get('history') or [],
                document_text=doc_text,
                file_name=fname,
                source_url=source_url,
            )
            if raw_bytes:
                result['file_name'] = fname
                if source_url:
                    result['source_url'] = source_url
                result['extracted_text'] = doc_text[:15000]
                result['viewer_html'] = viewer_service.build_viewer_html(fname, doc_text)
            return _json_response(200, result)
        except Exception as exc:
            return _json_response(500, {'detail': str(exc)})

    return _json_response(404, {'detail': f'Route not found: {method} {raw_path}'})

