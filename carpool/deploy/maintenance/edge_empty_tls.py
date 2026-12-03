"""Normalize missing TLS metadata on Nginx pre-upstream 400 records only.

NONE means no client certificate was verified, never successful authentication.
Raw source bytes and their cursor digest remain unchanged.
"""
def normalize(value):
    if (type(value) is dict and value.get('status') == 400
            and value.get('session') == '' and value.get('verify') == ''
            and value.get('connect') in ('', '-') and value.get('header') in ('', '-')):
        value = dict(value, session='.', verify='NONE')
    return value
