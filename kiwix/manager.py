#!/usr/bin/env python3
"""Kiwix app manager for Home Assistant.

Runs five things in one small process (standard library only):

* a supervisor that keeps ``kiwix-serve`` running for every ZIM file in the
  library directory and restarts it whenever the library changes (one
  instance on a published port, one behind Home Assistant ingress),
* a reverse proxy that exposes the ingress instance as ``reader/``,
* a publisher that exposes the library as ``sensor.kiwix_library`` in Home
  Assistant (for dashboards and automations),
* a client for the public Kiwix catalog (OPDS), and
* a resumable download manager, exposed through a small web UI that is
  served via Home Assistant ingress.
"""

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import posixpath
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LIBRARY_DIR = Path(os.environ.get("KIWIX_LIBRARY_DIR", "/share/kiwix"))
QUEUE_FILE = LIBRARY_DIR / ".downloads.json"
HIDDEN_FILE = LIBRARY_DIR / ".hidden.json"
BOOKMARKS_FILE = LIBRARY_DIR / ".bookmarks.json"
SETTINGS_FILE = LIBRARY_DIR / ".settings.json"
CATALOG_URL = os.environ.get(
    "KIWIX_CATALOG_URL", "https://library.kiwix.org/catalog/v2/entries"
)
DOWNLOAD_HOST = os.environ.get("KIWIX_DOWNLOAD_HOST", "download.kiwix.org")
KIWIX_SERVE = os.environ.get("KIWIX_SERVE_BIN", "/usr/local/bin/kiwix-serve")
READER_PORT = int(os.environ.get("KIWIX_READER_PORT", "8081"))
MANAGER_PORT = int(os.environ.get("MANAGER_PORT", "8099"))
# Home Assistant's ingress gateway; only it (and localhost) may reach the UI.
ALLOWED_CLIENTS = set(
    os.environ.get("KIWIX_ALLOWED_CLIENTS", "172.30.32.2,127.0.0.1").split(",")
)
HA_API_URL = os.environ.get("KIWIX_HA_API_URL", "http://supervisor/core/api")
HA_WS_ADDRESS = (os.environ.get("KIWIX_HA_WS_HOST", "supervisor"), int(os.environ.get("KIWIX_HA_WS_PORT", "80")))
SENSOR_ENTITY = "sensor.kiwix_library"
USER_AGENT = "ha-addon-kiwix (+https://github.com/okristensen/ha-addon-kiwix)"
WEB_DIR = Path(__file__).resolve().parent / "web"
SPACE_MARGIN = 1 << 30  # always keep 1 GiB free
OPTIONS_FILE = Path(os.environ.get("KIWIX_OPTIONS_FILE", "/data/options.json"))
STORAGE_ERROR = "Network storage is not mounted"
FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.zim")
ZIM_NAME_RE = re.compile(r"(.+)_(\d{4}-\d{2})\.zim")
INGRESS_PATH_RE = re.compile(r"/api/hassio_ingress/[A-Za-z0-9_-]+")
HOP_BY_HOP = {
    "connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
    "proxy-authenticate", "proxy-authorization", "server", "date",
}
FORWARDED_HEADERS = {
    "accept", "accept-language", "if-modified-since", "if-none-match", "range",
    "referer", "user-agent",
}



def load_options():
    """Read the app options that Home Assistant writes to /data/options.json."""
    try:
        data = json.loads(OPTIONS_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# With this option on, the library folder must be a mount of its own (Home
# Assistant network storage named after the folder). Without the mount the
# folder is a plain directory on Home Assistant's own disk, and a download
# would fill that disk instead of the network share.
REQUIRE_NETWORK_STORAGE = load_options().get("require_network_storage") is True


def storage_mounted():
    try:
        return os.path.ismount(LIBRARY_DIR)
    except OSError:
        return False


def storage_ok():
    return not REQUIRE_NETWORK_STORAGE or storage_mounted()


def storage_state():
    mounted = storage_mounted()
    return {
        "required": REQUIRE_NETWORK_STORAGE,
        "mounted": mounted,
        "ok": mounted or not REQUIRE_NETWORK_STORAGE,
    }


# Everything from a ZIM file (articles, images, scripts) is content from
# outside. It is served in a sandbox without allow-same-origin, so a script in
# an article gets an opaque origin and can reach neither the reader's own
# pages, nor the cookies, nor the API. kiwix-serve's own pages (viewer, search,
# catalog, skin) are exempt, and so are PDFs, where the sandbox breaks the
# viewer in some browsers.
SANDBOX_CSP = "sandbox allow-scripts allow-forms allow-popups"
OWN_PAGE_PREFIXES = ("/reader/skin/", "/reader/catalog/", "/reader/catch/")
OWN_PAGES = {
    "/reader", "/reader/search", "/reader/suggest", "/reader/viewer",
    "/reader/viewer_settings.js", "/reader/random", "/reader/nojs",
}
# Sandboxed frames send "Origin: null". Only the bookmark route answers them.
CORS_ROUTES = {"/api/bookmarks"}


def needs_sandbox(request_path, content_type):
    """Tell whether a reader response must carry the sandbox policy.

    The default is yes: only kiwix-serve's own pages and PDFs are left out.
    The path is normalised first (percent-decoding, "..", doubled slashes), so
    an odd spelling of a content path can never look like an own page.
    """
    if (content_type or "").split(";", 1)[0].strip().lower() == "application/pdf":
        return False
    path = urllib.parse.unquote(request_path.split("?", 1)[0].split("#", 1)[0])
    if "%" in path or "\\" in path or "\x00" in path:
        return True
    path = posixpath.normpath(path)
    if path.startswith("//"):
        path = "/" + path.lstrip("/")
    if path in OWN_PAGES or path.startswith(OWN_PAGE_PREFIXES):
        return False
    return True


def post_policy(route, origin, content_type):
    """Decide a POST before it reaches any route.

    Returns (status, error, cors_origin): status 0 lets the request on.
    cors_origin is "null" when the answer should carry CORS headers.
    """
    origin = (origin or "").strip()
    if origin == "null" and route not in CORS_ROUTES:
        return 403, "Forbidden", None
    if (content_type or "").split(";", 1)[0].strip().lower() != "application/json":
        return 415, "Content-Type must be application/json", None
    return 0, None, ("null" if origin == "null" else None)


STATIC_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
}


def log(message):
    print(time.strftime("%H:%M:%S"), message, flush=True)


# --------------------------------------------------------------------------
# kiwix-serve supervisor
# --------------------------------------------------------------------------
class KiwixServer:
    """Keeps one kiwix-serve process running for all ZIM files.

    ``root`` is the URL prefix kiwix-serve generates links for. An instance
    created with ``needs_root=True`` stays idle until a root has been set.
    """

    def __init__(self, name, port, needs_root=False):
        self.name = name
        self.port = port
        self.root = None
        self._needs_root = needs_root
        self._proc = None
        self._lock = threading.Lock()
        self._last_start = 0.0

    def set_root(self, root):
        if root != self.root:
            self.root = root
            self.restart()

    @staticmethod
    def zim_files():
        return sorted(LIBRARY_DIR.glob("*.zim"))

    @property
    def running(self):
        return self._proc is not None and self._proc.poll() is None

    def restart(self):
        with self._lock:
            self._stop()
            self._start()

    def stop(self):
        with self._lock:
            self._stop()

    def ensure_running(self):
        """Watchdog: bring the server back if it died (at most every 30 s)."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is not None:
                log(f"{self.name}: kiwix-serve exited with code {self._proc.returncode}")
                self._proc = None
            if (
                self._proc is None
                and self.zim_files()
                and time.monotonic() - self._last_start > 30
            ):
                self._start()

    def _start(self):
        if self._needs_root and not self.root:
            return
        files = self.zim_files()
        self._last_start = time.monotonic()
        if not files:
            log(f"{self.name}: no ZIM files yet - kiwix-serve not started")
            return
        # Only the manager's reader proxy talks to kiwix-serve, so it listens on loopback only.
        command = [KIWIX_SERVE, "--address=127.0.0.1", f"--port={self.port}"]
        if self.root:
            command.append(f"--urlRootLocation={self.root}")
        log(f"{self.name}: starting kiwix-serve with {len(files)} ZIM file(s)")
        self._proc = subprocess.Popen([*command, *map(str, files)])

    def _stop(self):
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        self._proc = None


reader = KiwixServer("ingress", READER_PORT, needs_root=True)
SERVERS = (reader,)


def restart_servers():
    for server in SERVERS:
        server.restart()
    publish_sensor()


def note_ingress_path(path):
    """Remember where Home Assistant mounts this app and serve the reader there."""
    if path and INGRESS_PATH_RE.fullmatch(path):
        reader.set_root(f"{path}/reader")


# --------------------------------------------------------------------------
# Catalog
# --------------------------------------------------------------------------
def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child_text(element, name):
    for child in element:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _is_download_host(hostname):
    """True for the Kiwix download host and its subdomains (e.g. lb.download...)."""
    hostname = (hostname or "").lower()
    return hostname == DOWNLOAD_HOST or hostname.endswith("." + DOWNLOAD_HOST)


def normalize_download_url(url):
    """Strip the Metalink suffix and upgrade Kiwix's http links to https."""
    if url.endswith(".meta4"):
        url = url[: -len(".meta4")]
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "http" and _is_download_host(parsed.hostname):
        url = parsed._replace(scheme="https").geturl()
    return url


def is_allowed_download_url(url):
    parsed = urllib.parse.urlparse(url)
    return (
        parsed.scheme == "https"
        and _is_download_host(parsed.hostname)
        and parsed.path.endswith(".zim")
    )


SEARCH_PAGE_CSS = """
:root{color-scheme:light dark;--bg:#f3f5f8;--card:#fff;--text:#14181d;--muted:#66707c;--border:#e1e5ea;--accent:#ea7b0c;--accent2:#f5a524;--chip:#eef1f5}
@media (prefers-color-scheme:dark){:root{--bg:#0f1216;--card:#1a1e24;--text:#eceff3;--muted:#8d97a3;--border:#292f37;--chip:#252b33}}
html,body{background:var(--bg)!important;color:var(--text)!important;overscroll-behavior:none!important}
body{margin:0!important;padding:14px 14px calc(88px + var(--kiwix-sab,env(safe-area-inset-bottom)))!important;
 font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif!important}
.header{font-size:14px!important;color:var(--muted)!important;margin:4px 2px 14px!important}
.header b{color:var(--text)!important}
ul{list-style:none!important;margin:0!important;padding:0!important}
.results li,li.result{background:var(--card)!important;border:1px solid var(--border)!important;border-radius:18px!important;
 padding:14px 16px!important;margin:0 0 12px!important;box-shadow:0 1px 2px rgba(16,24,40,.06),0 6px 18px rgba(16,24,40,.06);overflow:hidden}
.results a{color:var(--text)!important;text-decoration:none!important;font-weight:700!important;font-size:18px!important;
 line-height:1.3;overflow-wrap:anywhere;display:inline-block}
cite{display:block!important;font-style:normal!important;font-size:14px!important;color:var(--muted)!important;margin-top:6px;
 overflow-wrap:anywhere;max-height:6.6em;overflow:hidden}
cite b{color:var(--text)!important}
.book-title,.informations{display:inline-block!important;margin:10px 6px 0 0!important;padding:2px 10px;border-radius:999px;
 background:var(--chip)!important;color:var(--muted)!important;font-size:12px!important;font-weight:600}
footer{margin-top:18px}
footer ul{display:flex!important;flex-wrap:wrap;gap:8px;justify-content:center}
footer li a{display:block;padding:9px 15px;border-radius:12px;background:var(--card);border:1px solid var(--border);
 color:var(--text)!important;text-decoration:none!important;font-weight:600}
.kiwix-en-title{margin:26px 2px 10px;font-size:13px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
#kiwix-home-bar{position:fixed;left:0;right:0;bottom:0;z-index:2147483647;display:flex;justify-content:center;
 padding:10px 14px calc(10px + var(--kiwix-sab,env(safe-area-inset-bottom)));background:color-mix(in srgb,var(--bg) 82%,transparent);
 -webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px);border-top:1px solid var(--border)}
#kiwix-home-bar a{display:inline-flex;align-items:center;gap:6px;padding:10px 18px;border-radius:999px;color:#fff!important;
 text-decoration:none!important;font:600 15px system-ui,sans-serif;background:linear-gradient(135deg,var(--accent),var(--accent2))}
"""


HOME_ICON = (
    '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.2" '
    'stroke-linecap="round" stroke-linejoin="round" style="margin-right:7px"><path d="M3 11l9-8 9 8v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/></svg>'
)

# Adds the hits from the English books below the hits in your own language. The
# front page passes their ids in "xen" because Kiwix cannot search across languages.
ENGLISH_HITS_SNIPPET = r"""<script>(function(){
var p=new URLSearchParams(location.search),ids=(p.get("xen")||"").split(",").filter(Boolean),q=p.get("pattern");
if(!ids.length||!q)return;
var u=new URLSearchParams();
if(ids.length===1)u.set("content",ids[0]);else ids.forEach(function(i){u.append("books.name",i)});
u.set("pattern",q);
fetch("search?"+u).then(function(r){return r.ok?r.text():""}).then(function(h){
 if(!h)return;var d=new DOMParser().parseFromString(h,"text/html"),res=d.querySelector(".results");
 if(!res||!res.querySelector("li"))return;
 var t=document.createElement("h2");t.className="kiwix-en-title";t.textContent=__TITLE__;
 var anchor=document.querySelector("footer")||document.getElementById("kiwix-home-bar");
 anchor.parentNode.insertBefore(t,anchor);anchor.parentNode.insertBefore(document.importNode(res,true),anchor);
}).catch(function(){});
})();</script>"""


def add_back_link(html, accept_language, ingress_path):
    """Style a search result page like the front page and add a bar leading back to it."""
    label = HOME_ICON + ("Hjem" if accept_language.lower().startswith("da") else "Home")
    style = ("<style>" + SEARCH_PAGE_CSS + "</style>").encode()
    bar = f'<div id="kiwix-home-bar"><a href="{ingress_path}/reader/">{label}</a></div>'.encode()
    title = "P\u00e5 engelsk" if accept_language.lower().startswith("da") else "In English"
    bar += (ENGLISH_HITS_SNIPPET.replace("__TITLE__", json.dumps(title))).encode()
    lowered = html.lower()
    head = lowered.rfind(b"</head>")
    html = style + html if head == -1 else html[:head] + style + html[head:]
    index = html.lower().rfind(b"</body>")
    if index == -1:
        return html + bar
    return html[:index] + bar + html[index:]


BOOKMARK_SNIPPET = r"""<style>
#kiwix-bm{position:fixed;right:12px;bottom:calc(12px + var(--kiwix-sab,env(safe-area-inset-bottom)));z-index:2147483647;width:41px;height:41px;
 border-radius:50%;border:0;padding:0;display:grid;place-items:center;cursor:pointer;background:#fff;color:#ea7b0c;box-shadow:0 4px 14px rgba(0,0,0,.3)}
@media (prefers-color-scheme:dark){#kiwix-bm{background:#252b33}}
#kiwix-bm[hidden]{display:none}
#kiwix-bm svg{width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:2;stroke-linejoin:round}
#kiwix-bm.on svg{fill:currentColor}
#kiwix-bm-toast{position:fixed;right:12px;bottom:calc(64px + var(--kiwix-sab,env(safe-area-inset-bottom)));z-index:2147483647;
 background:rgba(20,24,29,.92);color:#fff;font:600 14px system-ui,sans-serif;padding:8px 14px;border-radius:999px;opacity:0;
 transform:translateY(6px);transition:opacity .2s,transform .2s;pointer-events:none}
#kiwix-bm-toast.show{opacity:1;transform:none}
</style>
<button id="kiwix-bm" type="button" hidden aria-pressed="false"><svg viewBox="0 0 24 24"><path d="M12 3.5l2.6 5.3 5.9.9-4.3 4.1 1 5.8-5.2-2.8-5.2 2.8 1-5.8-4.3-4.1 5.9-.9z"/></svg></button>
<div id="kiwix-bm-toast" role="status" aria-live="polite"></div>
<script>(function(){
var API=__API__,L=__LABELS__;
var real=new URL(location.href).origin,isViewer=/\/reader\/viewer\/?$/.test(location.pathname),vtitle="";
var btn=document.getElementById("kiwix-bm"),toast=document.getElementById("kiwix-bm-toast"),items=[],tt=0;
function cur(){
 var p=location.pathname,m,book,path,title;
 try{
  if(/\/reader\/viewer\/?$/.test(p)&&location.hash.length>1){
   m=decodeURIComponent(location.hash.slice(1)).split("/");book=m.shift();path=m.join("/");
   title=vtitle;
  }else if((m=p.match(/\/content\/([^\/]+)\/(.+)$/))){book=m[1];path=decodeURIComponent(m[2]);title=document.title}
 }catch(e){return null}
 if(!book||!path)return null;
 return{book:book,path:path,title:String(title||path.split("/").pop()).trim()}}
function has(c){return items.some(function(b){return b.book===c.book&&b.path===c.path})}
function show(){var c=cur();btn.hidden=!c;if(!c)return;var on=has(c);
 btn.classList.toggle("on",on);btn.setAttribute("aria-pressed",on?"true":"false");btn.setAttribute("aria-label",on?L.remove:L.add)}
function load(){fetch(API).then(function(r){return r.json()}).then(function(d){items=d.bookmarks||[];show()}).catch(show)}
function say(t){toast.textContent=t;toast.classList.add("show");clearTimeout(tt);tt=setTimeout(function(){toast.classList.remove("show")},1600)}
btn.addEventListener("click",function(){var c=cur();if(!c)return;var on=!has(c);
 items=items.filter(function(b){return!(b.book===c.book&&b.path===c.path)});if(on)items.unshift(c);show();say(on?L.added:L.removed);
 fetch(API,{method:"POST",credentials:"include",headers:{"Content-Type":"application/json"},body:JSON.stringify({action:on?"add":"remove",book:c.book,path:c.path,title:c.title})})
  .then(function(r){if(!r.ok)throw 0}).catch(function(){say(L.failed);load()})});
function start(){addEventListener("hashchange",show);addEventListener("pageshow",load);load()}
/* Article frames talk to the viewer with postMessage only. The viewer accepts messages from exactly
   its own iframe, whose sandboxed origin is "null"; the frame accepts replies from its parent at the
   page's own origin (taken from its URL; document.origin is "null" in a sandbox). */
if(isViewer){
 addEventListener("message",function(e){
  var f=document.querySelector("iframe"),d=e.data,m;
  if(e.origin!=="null"||!f||e.source!==f.contentWindow||!d||typeof d!=="object")return;
  if(d.kiwix==="hello"){e.source.postMessage({kiwix:"viewer"},"*")}
  else if(d.kiwix==="nav"&&typeof d.path==="string"){
   vtitle=String(d.title||"").slice(0,300);
   if((m=d.path.match(/\/content\/([^\/]+)\/(.+)$/)))try{history.replaceState(null,"","#"+m[1]+"/"+m[2])}catch(x){}
   show()}});
 start()
}else if(parent===window){start()}
else{
 var linked=false;
 addEventListener("message",function(e){if(e.source===parent&&e.origin===real&&e.data&&e.data.kiwix==="viewer")linked=true});
 /* No viewer answered: not framed by the reader, so this page carries its own button. */
 setTimeout(function(){if(!linked)start()},1500)
}
})();</script>"""

BOOKMARK_LABELS = {
    "da": {"add": "Tilføj bogmærke", "remove": "Fjern bogmærke", "added": "Gemt i bogmærker", "removed": "Bogmærke fjernet", "failed": "Kunne ikke gemme"},
    "en": {"add": "Add bookmark", "remove": "Remove bookmark", "added": "Saved to bookmarks", "removed": "Bookmark removed", "failed": "Could not save"},
}


def bookmark_snippet(accept_language, ingress_path):
    labels = BOOKMARK_LABELS["da" if accept_language.lower().startswith("da") else "en"]
    return (
        BOOKMARK_SNIPPET.replace("__API__", json.dumps(ingress_path + "/api/bookmarks"))
        .replace("__LABELS__", json.dumps(labels))
        .encode()
    )


def add_home_button(html, accept_language, ingress_path, pad=True):
    """Add a floating "front page" button, bottom left, to a reader page.

    It is shown on every page except an article inside the viewer's iframe,
    which goes without since the viewer page carries it (decided in the
    browser by looking at the parent page; the reader itself may sit in an
    iframe in the Home Assistant dashboard, so "framed" alone is not enough).
    """
    label = HOME_ICON + ("Hjem" if accept_language.lower().startswith("da") else "Home")
    back_label = "Tilbage" if accept_language.lower().startswith("da") else "Back"
    snippet = (
        "<style>html,body{overscroll-behavior:none}@media (prefers-color-scheme:dark){html{background:#121317}}#kiwixtoolbar{position:fixed!important;top:0!important;left:0!important;right:0!important;transform:none!important;opacity:1!important;visibility:visible!important;z-index:2147483000!important}html{scroll-padding-top:var(--kiwix-tbh,0px)}body{padding-top:var(--kiwix-tbh,0px)!important}.height_separator{display:none!important}#kiwix-spin{position:absolute;right:8px;top:50%;width:16px;height:16px;margin-top:-8px;box-sizing:border-box;border:2px solid rgba(128,128,128,.35);border-top-color:#ea7b0c;border-radius:50%;display:none;z-index:3;pointer-events:none;animation:kiwix-spin .7s linear infinite}.kiwix-busy #kiwix-spin{display:block}@keyframes kiwix-spin{to{transform:rotate(360deg)}}</style>"
        '<a id="kiwix-home-btn" href="' + ingress_path + '/reader/" style="display:none;position:fixed;left:50%;transform:translateX(-50%);'
        "bottom:calc(12px + var(--kiwix-sab,env(safe-area-inset-bottom)));z-index:2147483647;align-items:center;"
        "padding:10px 18px;border-radius:999px;color:#fff;text-decoration:none;"
        "font:600 15px system-ui,sans-serif;background:linear-gradient(135deg,#ea7b0c,#f5a524);"
        'box-shadow:0 4px 14px rgba(0,0,0,.3)">' + label + "</a>"
        '<button id="kiwix-back-btn" type="button" aria-label="' + back_label + '" style="display:none;position:fixed;left:12px;'
        "bottom:calc(12px + var(--kiwix-sab,env(safe-area-inset-bottom)));z-index:2147483647;width:41px;height:41px;"
        "border-radius:50%;border:0;padding:0;place-items:center;cursor:pointer;background:#fff;color:#ea7b0c;"
        'box-shadow:0 4px 14px rgba(0,0,0,.3)"><svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" '
        'stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 18l-6-6 6-6"/></svg></button>'
        "<style>@media (prefers-color-scheme:dark){#kiwix-back-btn{background:#252b33!important}}</style>"
        "<script>(function(){function f(){var b=document.getElementById(\"kiwixtoolbar\");document.documentElement.style.setProperty(\"--kiwix-tbh\",(b?b.offsetHeight:0)+\"px\")}f();addEventListener(\"load\",f);addEventListener(\"resize\",f);setInterval(f,700)})();</script>"
        "<script>(function(){var pend=0,typing=0,tm=0;function box(){return document.getElementById(\"kiwixsearchbox\")}function show(){var b=box();if(!b)return;var p=b.parentElement;var s=document.getElementById(\"kiwix-spin\");if(!s){s=document.createElement(\"span\");s.id=\"kiwix-spin\";s.setAttribute(\"aria-hidden\",\"true\");if(getComputedStyle(p).position===\"static\")p.style.position=\"relative\";p.appendChild(s)}document.documentElement.classList.toggle(\"kiwix-busy\",pend>0||typing>0);b.setAttribute(\"aria-busy\",(pend>0||typing>0)?\"true\":\"false\")}function isS(u){return/\\/suggest(\\?|$)/.test(String(u&&u.url||u))}var F=window.fetch;if(F)window.fetch=function(a){var q=isS(a);if(q){pend++;typing=0;show()}var r=F.apply(this,arguments);if(q){var d=function(){pend=Math.max(pend-1,0);show()};r.then(d,d)}return r};var X=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){if(isS(u)){var x=this;pend++;typing=0;show();x.addEventListener(\"loadend\",function(){pend=Math.max(pend-1,0);show()})}return X.apply(this,arguments)};document.addEventListener(\"input\",function(e){if(e.target&&e.target.id===\"kiwixsearchbox\"){typing=e.target.value.trim().length>=2?1:0;show();clearTimeout(tm);tm=setTimeout(function(){typing=0;show()},4000)}},true)})();</script>"
        "<script>(function(){var hb=document.getElementById(\"kiwix-home-btn\"),bb=document.getElementById(\"kiwix-back-btn\");"
        "function go(){hb.style.display=\"inline-flex\";bb.style.display=\"grid\";"
        "bb.onclick=function(){if(history.length>1)history.back();else location.href=hb.href};"
        + ('document.body.style.paddingBottom=\"calc(76px + var(--kiwix-sab,env(safe-area-inset-bottom)))\"' if pad else "")
        + "}"
        "var real=new URL(location.href).origin;"
        # Not framed, or the viewer itself: show the buttons. An article frame inside the viewer does
        # without (the viewer carries them): the viewer confirms itself by postMessage, never by
        # reading the parent's location.
        "if(parent===window||/\\/reader\\/viewer\\/?$/.test(location.pathname)){go();return}"
        "var ok=false;"
        "addEventListener(\"message\",function(e){if(e.source===parent&&e.origin===real&&e.data&&e.data.kiwix===\"viewer\")ok=true});"
        "function hi(){try{parent.postMessage({kiwix:\"hello\"},real);parent.postMessage({kiwix:\"nav\",path:location.pathname,title:document.title},real)}catch(x){}}"
        "hi();setTimeout(hi,400);setTimeout(function(){if(!ok)go()},1500)"
        "})();</script>"
    ).encode() + bookmark_snippet(accept_language, ingress_path)
    index = html.lower().rfind(b"</body>")
    if index == -1:
        return html + snippet
    return html[:index] + snippet + html[index:]


def parse_catalog(xml_bytes):
    """Parse a Kiwix OPDS feed into ``(total_results, entries)``."""
    root = ET.fromstring(xml_bytes)
    total = _to_int(_child_text(root, "totalResults"))
    entries = []
    for entry in root:
        if _local(entry.tag) != "entry":
            continue
        url, size = "", 0
        for link in entry:
            if _local(link.tag) == "link" and link.get("type") == "application/x-zim":
                url = link.get("href", "")
                size = _to_int(link.get("length"))
        url = normalize_download_url(url)
        if not url:
            continue
        entries.append(
            {
                "file": url.rsplit("/", 1)[-1],
                "url": url,
                "size": size,
                "title": _child_text(entry, "title"),
                "description": _child_text(entry, "summary"),
                "language": _child_text(entry, "language"),
                "category": _child_text(entry, "category"),
                "flavour": _child_text(entry, "flavour"),
                "updated": _child_text(entry, "updated")[:10],
                "articles": _to_int(_child_text(entry, "articleCount")),
            }
        )
    return total, entries


def fetch_catalog(query, lang, category, start, count=20):
    params = {"count": count, "start": start}
    if query:
        params["q"] = query
    if lang:
        params["lang"] = lang
    if category:
        params["category"] = category
    request = urllib.request.Request(
        f"{CATALOG_URL}?{urllib.parse.urlencode(params)}",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        total, entries = parse_catalog(response.read())
    return {"total": total, "start": start, "entries": entries}


# --------------------------------------------------------------------------
# Downloads
# --------------------------------------------------------------------------
class Job:
    def __init__(self, url, filename, size):
        self.url = url
        self.file = filename
        self.total = size
        self.done = 0
        self.status = "queued"  # queued | downloading | error
        self.error = ""
        self.cancel = threading.Event()

    def to_dict(self):
        return {
            "file": self.file,
            "total": self.total,
            "done": self.done,
            "status": self.status,
            "error": self.error,
        }


class DownloadManager:
    """Downloads one ZIM at a time, resuming partial files."""

    def __init__(self):
        self._jobs = {}
        self._lock = threading.Lock()
        self._slot = threading.Semaphore(1)

    def snapshot(self):
        with self._lock:
            return [job.to_dict() for job in self._jobs.values()]

    def _save_locked(self):
        """Remember unfinished downloads so they continue after a restart."""
        pending = [
            {"url": job.url, "size": job.total}
            for job in self._jobs.values()
            if job.status != "error" and not job.cancel.is_set()
        ]
        try:
            if pending:
                QUEUE_FILE.write_text(json.dumps(pending))
            else:
                QUEUE_FILE.unlink(missing_ok=True)
        except OSError as error:
            log(f"Could not save the download queue: {error}")

    def resume(self):
        """Restart downloads that were running when the app was stopped."""
        try:
            pending = json.loads(QUEUE_FILE.read_text())
        except (OSError, ValueError):
            return
        for entry in pending if isinstance(pending, list) else []:
            try:
                self.start(str(entry.get("url", "")), _to_int(entry.get("size")))
                log(f"Resuming download of {str(entry.get('url', '')).rsplit('/', 1)[-1]}")
            except (ValueError, AttributeError) as error:
                log(f"Not resuming a download: {error}")
        with self._lock:
            self._save_locked()

    def start(self, url, size):
        url = normalize_download_url(url)
        if not is_allowed_download_url(url):
            log(f"Rejected download URL: {url!r}")
            raise ValueError("Unsupported download URL")
        filename = url.rsplit("/", 1)[-1]
        if not FILENAME_RE.fullmatch(filename):
            raise ValueError("Unsupported file name")
        if (LIBRARY_DIR / filename).exists():
            raise ValueError("Already installed")
        if not storage_ok():
            raise ValueError(STORAGE_ERROR)
        with self._lock:
            existing = self._jobs.get(filename)
            if existing and existing.status != "error":
                raise ValueError("Already downloading")
            job = Job(url, filename, size)
            self._jobs[filename] = job
            self._save_locked()
        threading.Thread(target=self._run, args=(job,), daemon=True).start()

    def cancel(self, filename):
        """Cancel a running job, or dismiss a failed one."""
        with self._lock:
            job = self._jobs.get(filename)
            if job is None:
                return
            if job.status == "error":
                del self._jobs[filename]
            else:
                job.cancel.set()
            self._save_locked()

    def _finish(self, job):
        with self._lock:
            self._jobs.pop(job.file, None)
            self._save_locked()
        publish_sensor()

    def _run(self, job):
        part = LIBRARY_DIR / f"{job.file}.part"
        with self._slot:
            if job.cancel.is_set():
                self._finish(job)
                return
            job.status = "downloading"
            publish_sensor()
            try:
                self._download(job, part)
                if not job.cancel.is_set():
                    verify_sha256(job, part)
            except Exception as error:  # noqa: BLE001 - report any failure in the UI
                job.status = "error"
                job.error = str(error)
                log(f"Download of {job.file} failed: {error}")
                with self._lock:
                    self._save_locked()
                publish_sensor()
                return
        if job.cancel.is_set():
            part.unlink(missing_ok=True)
            self._finish(job)
            return
        part.rename(LIBRARY_DIR / job.file)
        log(f"Downloaded {job.file}")
        try:
            updates.after_install(job.file)
        except Exception as error:  # noqa: BLE001 - the new book is installed either way
            log(f"Could not finish the update of {job.file}: {error}")
        self._finish(job)
        restart_servers()

    def _download(self, job, part):
        offset = part.stat().st_size if part.exists() else 0
        job.done = offset
        if job.total and offset >= job.total:
            return  # partial file is already complete
        needed = max(job.total - offset, 0)
        if not storage_ok():
            raise OSError(STORAGE_ERROR)
        free = shutil.disk_usage(LIBRARY_DIR).free
        if needed + SPACE_MARGIN > free:
            raise OSError("Not enough free disk space")

        headers = {"User-Agent": USER_AGENT}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        request = urllib.request.Request(job.url, headers=headers)
        with urllib.request.urlopen(request, timeout=60) as response:
            if offset and response.status != 206:
                offset = 0  # server ignored Range - start over
            length = _to_int(response.headers.get("Content-Length"))
            if length:
                job.total = offset + length
            job.done = offset
            with open(part, "ab" if offset else "wb") as out:
                while True:
                    if job.cancel.is_set():
                        return
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    job.done += len(chunk)


def published_sha256(url):
    """The checksum Kiwix publishes next to a ZIM file (``<url>.sha256``), or None."""
    try:
        request = urllib.request.Request(url + ".sha256", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read(4096).decode("ascii", "replace")
    except (OSError, ValueError):
        return None
    match = re.match(r"\s*([0-9a-fA-F]{64})(\s|$)", text)
    return match.group(1).lower() if match else None


def verify_sha256(job, part):
    """Refuse a finished download whose checksum differs from the published one.

    A missing checksum file is not an error (the book is installed as before);
    a mismatch deletes the partial file and fails the job.
    """
    expected = published_sha256(job.url)
    if expected is None:
        log(f"No published checksum for {job.file} - not verified")
        return
    digest = hashlib.sha256()
    with open(part, "rb") as handle:
        while True:
            if job.cancel.is_set():
                return
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    if digest.hexdigest() != expected:
        part.unlink(missing_ok=True)
        raise OSError("Checksum mismatch - the download was discarded")
    log(f"Checksum verified for {job.file}")


downloads = DownloadManager()


# --------------------------------------------------------------------------
# Home Assistant sensor
# --------------------------------------------------------------------------
GIB = 1 << 30


def sensor_payload():
    """Build the ``sensor.kiwix_library`` state: ZIM count plus details."""
    files = []
    total = 0
    for path in KiwixServer.zim_files():
        size = path.stat().st_size
        total += size
        match = ZIM_NAME_RE.fullmatch(path.name)
        name = (match.group(1) if match else path.stem).replace("_", " ")
        files.append(
            {
                "name": name[:1].upper() + name[1:],
                "file": path.name,
                "date": match.group(2) if match else "",
                "size_gb": round(size / GIB, 2),
            }
        )
    active = [
        {
            "file": job["file"],
            "status": job["status"],
            "percent": int(job["done"] * 100 / job["total"]) if job["total"] else 0,
        }
        for job in downloads.snapshot()
        if job["status"] != "error"
    ]
    return {
        "state": len(files),
        "attributes": {
            "friendly_name": "Kiwix library",
            "icon": "mdi:book-open-page-variant",
            "files": files,
            "total_size_gb": round(total / GIB, 2),
            "free_space_gb": round(shutil.disk_usage(LIBRARY_DIR).free / GIB, 1),
            "storage_ok": storage_ok(),
            "reader_running": reader.running,
            "downloads": active,
            "updates": [
                {"file": i["file"], "new_file": i["new_file"], "title": i["title"],
                 "size_gb": round(i["size"] / GIB, 2)}
                for i in updates.snapshot()["items"]
            ],
            "auto_update": updates.settings()["auto_update"],
        },
    }


def publish_sensor():
    """Write the library to Home Assistant. Never raises: it is best effort."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    try:
        request = urllib.request.Request(
            f"{HA_API_URL}/states/{SENSOR_ENTITY}",
            data=json.dumps(sensor_payload()).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        urllib.request.urlopen(request, timeout=10).close()
    except Exception as error:  # noqa: BLE001 - best effort, report once per failure
        log(f"Could not update {SENSOR_ENTITY}: {error}")


# --------------------------------------------------------------------------
# Content updates
# --------------------------------------------------------------------------
# Kiwix publishes new builds of its books (a new date in the file name). Every
# local ``<name>_<YYYY-MM>.zim`` is compared with the catalog; a newer build is
# offered as an update, and downloaded automatically when auto-update is on.
# When the new file is in place the old one is removed, and bookmarks and the
# hidden flag move over to the new book.
CHECK_FIRST = 120
CHECK_EVERY = 12 * 3600


def split_zim_name(filename):
    match = ZIM_NAME_RE.fullmatch(filename)
    return (match.group(1), match.group(2)) if match else (None, None)


def pick_update(local_file, entries):
    """The newest catalog entry of the same book that is newer than ``local_file``."""
    base, date = split_zim_name(local_file)
    if not base:
        return None
    best = None
    for entry in entries:
        entry_base, entry_date = split_zim_name(entry["file"])
        if entry_base == base and entry_date > date and (best is None or entry_date > best[0]):
            best = (entry_date, entry)
    return best[1] if best else None


def read_json(path, default):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    os.replace(temp, path)


def rename_book_everywhere(old_file, new_file):
    """Point bookmarks and the hidden flag at the new build of a book."""
    old_id, new_id = old_file[:-4], new_file[:-4]
    with _bookmarks_lock:
        data = _read_bookmarks()
        changed = False
        for items in data.values():
            for item in items if isinstance(items, list) else []:
                if item.get("book") == old_id:
                    item["book"] = new_id
                    changed = True
        if changed:
            write_json(BOOKMARKS_FILE, data)
    hidden = hidden_books()
    if old_file in hidden:
        hidden.discard(old_file)
        hidden.add(new_file)
        write_json(HIDDEN_FILE, sorted(hidden))


class UpdateChecker:
    def __init__(self):
        self._lock = threading.Lock()
        self.available = {}  # local file -> update info
        self.checked = 0
        self.error = ""
        self.running = False

    # -- settings ---------------------------------------------------------
    def settings(self):
        data = read_json(SETTINGS_FILE, {})
        return {
            "auto_update": bool(data.get("auto_update")),
            "replace": data.get("replace") if isinstance(data.get("replace"), dict) else {},
            "notified": data.get("notified") if isinstance(data.get("notified"), list) else [],
        }

    def save(self, **changes):
        with self._lock:
            data = self.settings()
            data.update(changes)
            write_json(SETTINGS_FILE, data)

    def set_auto(self, enabled):
        self.save(auto_update=bool(enabled))
        if enabled:
            threading.Thread(target=self.check, daemon=True).start()

    # -- checking ---------------------------------------------------------
    def snapshot(self):
        local = {path.name for path in KiwixServer.zim_files()}
        with self._lock:
            items = [dict(info) for name, info in self.available.items() if name in local]
        return {
            "items": items,
            "checked": self.checked,
            "checking": self.running,
            "error": self.error,
            "auto_update": self.settings()["auto_update"],
        }

    def check(self):
        """Ask the catalog about every installed book. Safe to call from any thread."""
        if self.running:
            return
        self.running = True
        found, error = {}, ""
        try:
            local = [path.name for path in KiwixServer.zim_files()]
            installed = set(local)
            for name in local:
                base, _date = split_zim_name(name)
                if not base:
                    continue
                try:
                    params = {"name": base, "count": 50}
                    request = urllib.request.Request(
                        f"{CATALOG_URL}?{urllib.parse.urlencode(params)}",
                        headers={"User-Agent": USER_AGENT},
                    )
                    with urllib.request.urlopen(request, timeout=30) as response:
                        _total, entries = parse_catalog(response.read())
                except Exception as exc:  # noqa: BLE001 - one book failing must not stop the rest
                    error = f"{base}: {exc}"
                    log(f"Update check failed for {base}: {exc}")
                    continue
                entry = pick_update(name, entries)
                if entry and entry["file"] not in installed:
                    found[name] = {
                        "file": name,
                        "new_file": entry["file"],
                        "url": entry["url"],
                        "size": entry["size"],
                        "title": entry["title"],
                        "updated": entry["updated"],
                    }
        finally:
            with self._lock:
                self.available = found
                self.checked = int(time.time())
                self.error = error
            self.running = False
        log(f"Update check done: {len(found)} update(s) available")
        self.notify_and_auto()
        publish_sensor()

    def notify_and_auto(self):
        settings = self.settings()
        auto = settings["auto_update"]
        fresh = []
        for info in list(self.available.values()):
            if auto and self._try_start(info):
                continue
            if info["new_file"] not in settings["notified"]:
                fresh.append(info)
        if fresh:
            names = ", ".join(info["title"] or info["new_file"] for info in fresh)
            if notify_ha("Opslag: opdatering tilgængelig", f"Nyt indhold fra Kiwix: {names}. Åbn Opslag for at opdatere."):
                self.save(notified=(settings["notified"] + [i["new_file"] for i in fresh])[-200:])

    def _try_start(self, info):
        """Queue one update if there is room for it next to the downloads already queued."""
        queued = sum(
            max(job["total"] - job["done"], 0)
            for job in downloads.snapshot()
            if job["status"] != "error"
        )
        if any(j["file"] == info["new_file"] for j in downloads.snapshot()):
            return True
        if not storage_ok():
            return False
        free = shutil.disk_usage(LIBRARY_DIR).free
        # The old file stays until the new one is complete, so both must fit.
        if info["size"] and free < queued + info["size"] + SPACE_MARGIN:
            return False
        try:
            self.start_update(info["file"])
            return True
        except ValueError:
            return False

    # -- updating ---------------------------------------------------------
    def start_update(self, local_file):
        with self._lock:
            info = self.available.get(local_file)
        if info is None:
            raise ValueError("No update available")
        replace = self.settings()["replace"]
        replace[info["new_file"]] = local_file
        self.save(replace=replace)
        try:
            downloads.start(info["url"], info["size"])
        except ValueError:
            replace.pop(info["new_file"], None)
            self.save(replace=replace)
            raise

    def after_install(self, new_file):
        """Called when ``new_file`` has been downloaded: retire the book it replaces."""
        replace = self.settings()["replace"]
        old_file = replace.pop(new_file, None)
        if not old_file:
            return
        self.save(replace=replace)
        rename_book_everywhere(old_file, new_file)
        (LIBRARY_DIR / old_file).unlink(missing_ok=True)
        with self._lock:
            self.available.pop(old_file, None)
        log(f"Updated {old_file} -> {new_file}")
        notify_ha("Opslag: opdateret", f"{new_file} er hentet, og den gamle version er fjernet.")

    def loop(self):
        time.sleep(CHECK_FIRST)
        while True:
            try:
                self.check()
            except Exception as error:  # noqa: BLE001 - keep the loop alive
                log(f"Update check crashed: {error}")
            time.sleep(CHECK_EVERY)


def notify_ha(title, message):
    """Create a persistent notification in Home Assistant. Best effort."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return False
    try:
        request = urllib.request.Request(
            f"{HA_API_URL}/services/persistent_notification/create",
            data=json.dumps({"title": title, "message": message, "notification_id": "kiwix_update"}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(request, timeout=10).close()
        return True
    except Exception as error:  # noqa: BLE001
        log(f"Could not send notification: {error}")
        return False


updates = UpdateChecker()


# --------------------------------------------------------------------------
# Who is an administrator?
# --------------------------------------------------------------------------
# Home Assistant ingress tells the app which user is calling (X-Remote-User-Id)
# but not whether that user is an administrator, so the list of users is read
# from Home Assistant's websocket API with the app's own token.
class _WebSocket:
    """Just enough of a websocket client to ask Home Assistant one question."""

    def __init__(self, address, path, timeout=10):
        self.sock = socket.create_connection(address, timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {address[0]}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        self.buffer = b""
        while b"\r\n\r\n" not in self.buffer:
            self.buffer += self._read(4096)
        head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OSError("websocket upgrade refused")

    def _read(self, size):
        chunk = self.sock.recv(size)
        if not chunk:
            raise OSError("websocket closed")
        return chunk

    def _take(self, size):
        while len(self.buffer) < size:
            self.buffer += self._read(65536)
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def send(self, payload):
        data = json.dumps(payload).encode()
        mask = os.urandom(4)
        size = len(data)
        if size < 126:
            header = bytes([0x81, 0x80 | size])
        elif size < 65536:
            header = bytes([0x81, 0x80 | 126]) + struct.pack(">H", size)
        else:
            header = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", size)
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
        self.sock.sendall(header + mask + masked)

    def receive(self):
        message = b""
        while True:
            first, second = self._take(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack(">H", self._take(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self._take(8))[0]
            data = self._take(size)  # server frames are not masked
            opcode = first & 0x0F
            if opcode == 8:
                raise OSError("websocket closed")
            if opcode in (9, 10):
                continue  # ping/pong
            message += data
            if first & 0x80:
                return json.loads(message)

    def close(self):
        self.sock.close()


def fetch_admin_ids():
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise OSError("no SUPERVISOR_TOKEN")
    ws = _WebSocket(HA_WS_ADDRESS, "/core/websocket")
    try:
        ws.receive()  # auth_required
        ws.send({"type": "auth", "access_token": token})
        if ws.receive().get("type") != "auth_ok":
            raise OSError("Home Assistant refused the app token")
        ws.send({"id": 1, "type": "config/auth/list"})
        while True:
            reply = ws.receive()
            if reply.get("id") == 1:
                break
        if not reply.get("success"):
            raise OSError(f"could not list users: {reply.get('error')}")
        return {
            user["id"]
            for user in reply["result"]
            if user.get("is_owner") or "system-admin" in user.get("group_ids", [])
        }
    finally:
        ws.close()


class Admins:
    """Cached list of Home Assistant administrators."""

    def __init__(self, ttl=60):
        self._ttl = ttl
        self._ids = set()
        self._fetched = None
        self._lock = threading.Lock()

    def is_admin(self, user_id):
        if not user_id:
            return False
        with self._lock:
            now = time.monotonic()
            if self._fetched is None or now - self._fetched > self._ttl:
                try:
                    self._ids = fetch_admin_ids()
                    self._fetched = now
                except (OSError, ValueError, KeyError) as error:
                    log(f"Could not read the administrator list: {error}")
                    self._fetched = now - self._ttl + 10  # try again in 10 s
            return user_id in self._ids


admins = Admins()


# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------
def hidden_books():
    """Files an administrator has hidden from the front page list."""
    try:
        return set(json.loads(HIDDEN_FILE.read_text()))
    except (OSError, ValueError, TypeError):
        return set()


def set_hidden(file, hidden):
    name = Path(file).name
    if not name.endswith(".zim"):
        raise ValueError("Not a ZIM file")
    current = hidden_books()
    current.add(name) if hidden else current.discard(name)
    HIDDEN_FILE.write_text(json.dumps(sorted(current)))


BOOK_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")
_bookmarks_lock = threading.Lock()


def _read_bookmarks():
    try:
        data = json.loads(BOOKMARKS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get_bookmarks(user):
    """The bookmarks of one Home Assistant user, newest first."""
    with _bookmarks_lock:
        items = _read_bookmarks().get(user or "_", [])
    return items if isinstance(items, list) else []


def change_bookmark(user, action, book, path, title):
    """Add or remove one bookmark (an article in a book) for a user."""
    if action not in ("add", "remove"):
        raise ValueError("Unknown action")
    if not BOOK_ID_RE.fullmatch(book) or not path or len(path) > 500:
        raise ValueError("Invalid bookmark")
    key = user or "_"
    with _bookmarks_lock:
        data = _read_bookmarks()
        items = [b for b in data.get(key, []) if not (b.get("book") == book and b.get("path") == path)]
        if action == "add":
            items.insert(0, {"book": book, "path": path, "title": title.strip()[:200] or path, "added": int(time.time())})
        data[key] = items[:500]
        BOOKMARKS_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = BOOKMARKS_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(data))
        os.replace(temp, BOOKMARKS_FILE)


def library_state():
    files = []
    hidden = hidden_books()
    for path in KiwixServer.zim_files():
        info = path.stat()
        files.append({"file": path.name, "size": info.st_size, "mtime": int(info.st_mtime),
                      "hidden": path.name in hidden})
    return {
        "running": reader.running,
        "reader": reader.running,
        "free": shutil.disk_usage(LIBRARY_DIR).free,
        "storage": storage_state(),
        "library": files,
        "downloads": downloads.snapshot(),
        "updates": updates.snapshot(),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "KiwixManager"

    def log_message(self, fmt, *args):
        log(f"{self.client_address[0]} {fmt % args}")

    # -- helpers ---------------------------------------------------------
    _cors_origin = None

    def _send(self, status, body, content_type):
        self.send_response(status)
        if self._cors_origin:
            self.send_header("Access-Control-Allow-Origin", self._cors_origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, payload):
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _body(self):
        length = min(_to_int(self.headers.get("Content-Length")), 65536)
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return {}

    def _guard(self):
        if self.client_address[0] not in ALLOWED_CLIENTS:
            self._json(403, {"error": "Forbidden"})
            return False
        return True

    def _is_admin(self):
        return admins.is_admin(self.headers.get("X-Remote-User-Id", "").strip())

    # -- routes ----------------------------------------------------------
    def do_GET(self):  # noqa: N802 - http.server naming
        if not self._guard():
            return
        note_ingress_path(self.headers.get("X-Ingress-Path", ""))
        parsed = urllib.parse.urlparse(self.path)
        route = "/" + parsed.path.strip("/")
        if route == "/reader" and not parsed.path.endswith("/"):
            self.send_response(302)
            self.send_header("Location", "reader/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif route == "/reader":
            # The reader's own front page is replaced by ours (web/home.html).
            self._send(200, (WEB_DIR / "home.html").read_bytes(), "text/html; charset=utf-8")
        elif route.startswith("/reader/"):
            self._proxy_reader()
        elif route == "/api/state":
            self._json(200, library_state())
        elif route == "/api/me":
            self._json(200, {"admin": self._is_admin(), **self._network()})
        elif route == "/api/bookmarks":
            # Sandboxed article frames read their own bookmarks too (Origin: null).
            if self.headers.get("Origin", "").strip() == "null":
                self._cors_origin = "null"
            self._json(200, {"bookmarks": get_bookmarks(self.headers.get("X-Remote-User-Id", "").strip())})
        elif route == "/api/catalog":
            if self._is_admin():
                self._catalog(urllib.parse.parse_qs(parsed.query))
            else:
                self._json(403, {"error": "Administrators only"})
        elif route in ("/", "/index.html") and not self._is_admin():
            # Managing content is for administrators; everyone else gets the reader.
            self.send_response(302)
            self.send_header("Location", "reader/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            name = "index.html" if route == "/" else route.lstrip("/")
            if name in STATIC_TYPES:
                self._send(200, (WEB_DIR / name).read_bytes(), STATIC_TYPES[name])
            else:
                self._json(404, {"error": "Not found"})

    def do_OPTIONS(self):  # noqa: N802
        """CORS preflight: only the bookmark route, only for sandboxed frames (Origin: null)."""
        if not self._guard():
            return
        route = "/" + urllib.parse.urlparse(self.path).path.strip("/")
        if route in CORS_ROUTES and self.headers.get("Origin", "").strip() == "null":
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "null")
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json(403, {"error": "Forbidden"})

    def do_POST(self):  # noqa: N802
        if not self._guard():
            return
        route = "/" + urllib.parse.urlparse(self.path).path.strip("/")
        status, error, cors = post_policy(
            route, self.headers.get("Origin", ""), self.headers.get("Content-Type", "")
        )
        if status:
            self._json(status, {"error": error})
            return
        self._cors_origin = cors
        if route == "/api/bookmarks":
            # Bookmarks belong to the person using the app, not only to administrators.
            body = self._body()
            try:
                change_bookmark(
                    self.headers.get("X-Remote-User-Id", "").strip(),
                    str(body.get("action", "")),
                    str(body.get("book", "")),
                    str(body.get("path", "")),
                    str(body.get("title", "")),
                )
            except ValueError as error:
                self._json(400, {"error": str(error)})
                return
            except OSError as error:
                log(f"Could not save bookmarks: {error}")
                self._json(500, {"error": "Could not save the bookmark"})
                return
            self._json(200, {"ok": True})
            return
        if not self._is_admin():
            self._json(403, {"error": "Administrators only"})
            return
        body = self._body()
        try:
            if route == "/api/download":
                downloads.start(str(body.get("url", "")), _to_int(body.get("size")))
            elif route == "/api/cancel":
                downloads.cancel(str(body.get("file", "")))
            elif route == "/api/delete":
                self._delete(str(body.get("file", "")))
            elif route == "/api/update":
                updates.start_update(str(body.get("file", "")))
            elif route == "/api/update-all":
                for info in updates.snapshot()["items"]:
                    try:
                        updates.start_update(info["file"])
                    except ValueError:
                        pass
            elif route == "/api/update-check":
                threading.Thread(target=updates.check, daemon=True).start()
            elif route == "/api/auto-update":
                updates.set_auto(bool(body.get("enabled")))
            elif route == "/api/visibility":
                set_hidden(str(body.get("file", "")), bool(body.get("hidden")))
            else:
                self._json(404, {"error": "Not found"})
                return
        except ValueError as error:
            self._json(400, {"error": str(error)})
            return
        self._json(200, {"ok": True})

    def _network(self):
        """Tell whether the caller reached Home Assistant from the home network or the internet.

        Ingress passes the caller's address on in X-Forwarded-For. A private
        address means the home network; a public one means the internet (for
        example Nabu Casa or a port forward). Loopback or no address says
        nothing, so no verdict is given then.
        """
        raw = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            return {"network": None, "client_ip": raw}
        if address.is_loopback:
            return {"network": None, "client_ip": raw}
        return {"network": "local" if address.is_private else "remote", "client_ip": raw}

    def _proxy_reader(self):
        """Forward a request to the ingress kiwix-serve instance."""
        if not reader.running or not reader.root:
            self._json(503, {"error": "The reader is not running yet"})
            return
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() in FORWARDED_HEADERS
        }
        headers["Host"] = self.headers.get("Host", "")
        page_path = self.path.split("?", 1)[0]
        if page_path.startswith("/reader/") and page_path != "/reader/" and not page_path.startswith("/reader/skin/"):
            # Pages get the Home button added, so a cached copy from before
            # (a 304 answer) must never be reused.
            for key in [k for k in headers if k.lower() in ("if-none-match", "if-modified-since")]:
                del headers[key]
        # kiwix-serve is configured with the full ingress prefix as its root,
        # so the prefix Home Assistant strips has to be added back.
        ingress_path = reader.root.removesuffix("/reader")
        upstream_path = ingress_path + self.path
        connection = http.client.HTTPConnection("127.0.0.1", reader.port, timeout=60)
        started = False
        try:
            connection.request("GET", upstream_path, headers=headers)
            upstream = connection.getresponse()
            # Search result pages and articles opened on their own have no way
            # back to the front page, so they get one; the viewer has a toolbar.
            body = None
            page = self.path.split("?", 1)[0]
            decorate = None
            if page.rstrip("/") == "/reader/search":
                decorate = add_back_link
            elif (
                page.startswith("/reader/")
                and page != "/reader/"
                and not page.startswith("/reader/skin/")
            ):
                decorate = add_home_button
                if page.rstrip("/") == "/reader/viewer":
                    # The viewer sizes its own iframe to the window, so extra
                    # padding would push the article under the screen edge.
                    decorate = lambda html, lang, root: add_home_button(html, lang, root, pad=False)
            if (
                decorate
                and (upstream.status == 200 or upstream.status >= 400)
                and upstream.getheader("Content-Type", "").startswith("text/html")
                and not upstream.getheader("Content-Encoding")
            ):
                body = decorate(
                    upstream.read(),
                    self.headers.get("Accept-Language", ""),
                    ingress_path,
                )
            self.send_response(upstream.status)
            for key, value in upstream.getheaders():
                if key.lower() in HOP_BY_HOP or (body is not None and key.lower() == "content-length"):
                    continue
                self.send_header(key, value)
            if needs_sandbox(self.path, upstream.getheader("Content-Type", "")):
                self.send_header("Content-Security-Policy", SANDBOX_CSP)
            if body is not None:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            started = True
            if body is not None:
                self.wfile.write(body)
            else:
                while chunk := upstream.read(65536):
                    self.wfile.write(chunk)
        except (OSError, http.client.HTTPException) as error:
            log(f"Reader proxy error: {error}")
            if not started:
                self._json(502, {"error": "The reader did not respond"})
        finally:
            connection.close()

    def _catalog(self, query):
        def first(key):
            return query.get(key, [""])[0]

        try:
            result = fetch_catalog(
                first("q"),
                first("lang"),
                first("category"),
                max(_to_int(first("start")), 0),
            )
        except (urllib.error.URLError, ET.ParseError, OSError) as error:
            log(f"Catalog request failed: {error}")
            self._json(502, {"error": "Could not reach the Kiwix catalog"})
            return
        self._json(200, result)

    @staticmethod
    def _delete(filename):
        if not FILENAME_RE.fullmatch(filename):
            raise ValueError("Invalid file name")
        path = LIBRARY_DIR / filename
        if not path.is_file():
            raise ValueError("File not found")
        path.unlink()
        log(f"Deleted {filename}")
        restart_servers()


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
def watchdog(interval=15, publish_every=60):
    elapsed = 0
    while True:
        time.sleep(interval)
        elapsed += interval
        for server in SERVERS:
            server.ensure_running()
        if elapsed >= publish_every:
            # Re-publish regularly: the entity disappears when Home Assistant restarts.
            elapsed = 0
            publish_sensor()


def main():
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("0.0.0.0", MANAGER_PORT), Handler)

    def shutdown(*_):
        log("Shutting down")
        for kiwix_server in SERVERS:
            kiwix_server.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    restart_servers()
    downloads.resume()
    threading.Thread(target=watchdog, daemon=True).start()
    threading.Thread(target=updates.loop, daemon=True).start()

    log(f"Manager listening on port {MANAGER_PORT}, library in {LIBRARY_DIR}")
    if REQUIRE_NETWORK_STORAGE:
        log("Network storage is required: "
            + ("mounted" if storage_mounted() else "NOT mounted, downloads are refused"))
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
