"""Lets the openGym phone app reach the openGym app's API through Home Assistant.

Serves /opengym/api/... without a Home Assistant login and forwards it to the openGym app,
which checks its own pairing codes and tokens. Only the API: no pages, and no way to sign up.
"""
from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.http import request_handler_factory
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_UPSTREAM, DOMAIN

# Not ours to pass on: hop-by-hop headers, Home Assistant's own cookies (the ingress session
# among them), and forwarding headers a caller could have made up.
# content-encoding too: aiohttp has already unzipped the body by the time it is read here.
DROP = {"host", "cookie", "connection", "keep-alive", "transfer-encoding", "content-length", "upgrade",
        "content-encoding",
        "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "cf-connecting-ip"}
DROP_BACK = {"connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding", "set-cookie"}
# The request headers openGym's own preflight allows (api/server.js).
CORS_HEADERS = ("Content-Type, Authorization, CF-Access-Client-Id, CF-Access-Client-Secret, "
                "X-OpenGym-Account, If-Match, Content-Encoding")


async def async_setup_entry(hass, entry):
    # aiohttp cannot take a route away again, so the view is registered once and reads its
    # target from here: reconfiguring or removing the entry takes effect without a restart.
    if DOMAIN not in hass.data:
        hass.http.register_view(ProxyView(hass))
    hass.data[DOMAIN] = entry.data[CONF_UPSTREAM].rstrip("/")
    return True


async def async_unload_entry(hass, entry):
    hass.data[DOMAIN] = None
    return True


class ProxyView(HomeAssistantView):
    url = "/opengym/api/{path:.*}"
    name = "opengym_proxy"
    requires_auth = False  # openGym checks its own codes and tokens

    def __init__(self, hass):
        self.hass = hass

    def register(self, hass, app, router):
        # Not the standard registration: Home Assistant's own CORS layer would answer the preflight
        # and refuses any request header off its fixed list, Content-Encoding among them, which the
        # phone app sends with every sync (openGym 1.4.6 and later).
        handler = request_handler_factory(hass, self, self._proxy)
        routes = [router.add_route(method, self.url, handler)
                  for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")]
        routes.append(router.add_route(
            "OPTIONS", self.url, request_handler_factory(hass, self, self._preflight)))
        return routes

    async def _preflight(self, request, path):
        return web.Response(status=204, headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET,POST,PUT,PATCH,DELETE,OPTIONS",
            "Access-Control-Allow-Headers": CORS_HEADERS,
            "Access-Control-Max-Age": "600",
        })

    async def _proxy(self, request, path):
        upstream = self.hass.data.get(DOMAIN)
        if not upstream:
            raise web.HTTPNotFound
        # This address is on the internet. A paired phone never creates a profile, so nobody
        # arriving this way may: profiles are made in the openGym panel inside Home Assistant.
        if path.startswith("register/"):
            return web.json_response({"error": "create profiles in Home Assistant"}, status=403)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in DROP}
        headers["X-Forwarded-For"] = request.remote or ""
        async with async_get_clientsession(self.hass).request(
            request.method, f"{upstream}/api/{path}", params=request.query, headers=headers,
            data=request.content if request.can_read_body else None, allow_redirects=False,
        ) as res:
            back = web.StreamResponse(status=res.status, headers={
                k: v for k, v in res.headers.items()
                if k.lower() not in DROP_BACK and not k.lower().startswith("access-control-")})
            # No credentials are allowed with it: the phone app signs in with a Bearer token.
            back.headers["Access-Control-Allow-Origin"] = "*"
            back.headers["Access-Control-Expose-Headers"] = "Content-Length"
            await back.prepare(request)
            async for chunk in res.content.iter_chunked(65536):
                await back.write(chunk)
            await back.write_eof()
            return back
