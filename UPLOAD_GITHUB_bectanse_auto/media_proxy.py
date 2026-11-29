"""Stream authorized media from the private persistent runtime, preserving Range."""
import os
import requests
from flask import Response, request, stream_with_context


def remote_media():
    origin=os.environ.get('BECTANSE_MEDIA_ORIGIN','').rstrip('/')
    if not origin:
        return None
    headers={k:request.headers[k] for k in ('Cookie','Range','If-Range','If-None-Match','If-Modified-Since') if k in request.headers}
    upstream=requests.request(request.method,origin+request.path,headers=headers,
        timeout=(3,30),stream=True,allow_redirects=False)
    response_headers={k:v for k,v in upstream.headers.items() if k.lower() in {
        'content-type','content-length','content-range','accept-ranges','etag','last-modified','cache-control','location'}}
    def body():
        try:
            yield from upstream.iter_content(64*1024)
        finally:
            upstream.close()
    if request.method=='HEAD':
        upstream.close()
        return Response(status=upstream.status_code,headers=response_headers)
    return Response(stream_with_context(body()),status=upstream.status_code,headers=response_headers)
