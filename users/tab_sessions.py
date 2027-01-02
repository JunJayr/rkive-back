"""Isolate browser logins without exposing JWTs to JavaScript."""
import re

from django.utils.cache import patch_cache_control


TAB_PATH = re.compile(r'^/api/tabs/([0-9a-f]{32})/')
COOKIE_NAMES = ('access', 'refresh', 'rkive_application')


def tab_sessions(get_response):
    def middleware(request):
        match = TAB_PATH.match(request.path_info)
        if not match:
            return get_response(request)

        # Route to the existing API. The random path selects a cookie scope;
        # knowing the path alone grants no access. Ignore legacy root cookies.
        prefix = match.group()
        request.tab_session = True
        request.path_info = '/api/' + request.path_info[len(prefix):]
        for name in COOKIE_NAMES:
            request.COOKIES.pop(name, None)
            scoped = request.COOKIES.get(f'{name}_{match[1]}')
            if scoped:
                request.COOKIES[name] = scoped

        response = get_response(request)
        for name in COOKIE_NAMES:
            cookie = response.cookies.pop(name, None)
            if cookie is not None:
                # Apply the same scope to issuance, refresh and deletion.
                key = f'{name}_{match[1]}'
                response.cookies[key] = cookie.value
                response.cookies[key].update(cookie)
                response.cookies[key]['path'] = prefix
        patch_cache_control(response, private=True, no_store=True)
        return response

    return middleware
