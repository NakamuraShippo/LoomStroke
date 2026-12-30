"""Static content of the browser authorization page.

Kept as Python strings so no package-data entry is needed. The page loads
only same-origin script and style (see the CSP in ``server``) and never
submits a form: the script posts the pairing code with ``fetch`` and then
navigates to the redirect URL the server returns.
"""

from __future__ import annotations

import html

AUTHORIZE_HTML = """<!DOCTYPE html>
<html lang="{{LANG}}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{title}}</title>
<link rel="stylesheet" href="/oauth/authorize.css">
</head>
<body>
<main id="app" data-request-id="{{REQUEST_ID}}" data-msg-wrong_code="{{wrong_code}}"
 data-msg-expired="{{expired}}" data-msg-invalid="{{invalid}}" data-msg-busy="{{busy}}">
<h1>{{heading}}</h1>
<section id="pair">
<p>{{instructions}}</p>
<label for="code">{{code_label}}</label>
<input id="code" autocomplete="one-time-code" autocapitalize="characters"
 spellcheck="false" maxlength="16">
<button id="submit" type="button">{{continue}}</button>
<p id="message" role="status"></p>
</section>
<section id="wait" hidden>
<p>{{waiting}}</p>
</section>
</main>
<script src="/oauth/authorize.js"></script>
</body>
</html>
"""

# Page text by language. Chosen from the browser's Accept-Language; English
# otherwise. Values are HTML-escaped when the page is built.
AUTHORIZE_TEXTS = {
    "en": {
        "title": "LoomStroke - Connect",
        "heading": "Connect to LoomStroke",
        "instructions": (
            "In LoomStroke, open Preferences > LoomStroke MCP > Remote access and choose "
            "Add remote connection. Enter the code it shows."
        ),
        "code_label": "Pairing code",
        "continue": "Continue",
        "waiting": "Approve the request in the LoomStroke window. This page continues by itself.",
        "wrong_code": (
            "The code is not correct, or it has expired. Show a new code in LoomStroke."
        ),
        "expired": "This request has expired. Start the connection again from the client.",
        "invalid": "The request could not be read.",
        "busy": "Too many attempts. Wait a minute and try again.",
    },
    "ja": {
        "title": "LoomStroke - 接続",
        "heading": "LoomStroke に接続",
        "instructions": (
            "LoomStroke で「環境設定」>「LoomStroke MCP」>「リモート接続」を開き、"
            "「リモート接続を追加」を押してください。表示されたコードを入力します。"
        ),
        "code_label": "ペアリングコード",
        "continue": "続ける",
        "waiting": "LoomStroke の画面で接続を許可してください。このページは自動で先へ進みます。",
        "wrong_code": (
            "コードが違うか、期限が切れています。LoomStroke で新しいコードを表示してください。"
        ),
        "expired": "この要求は期限が切れました。接続元のアプリから接続し直してください。",
        "invalid": "要求を読み取れませんでした。",
        "busy": "試行回数が多すぎます。1 分ほど待ってからやり直してください。",
    },
}


def authorize_language(accept_language: str | None) -> str:
    """Pick the page language from an Accept-Language header."""
    best, best_q = "en", 0.0
    for part in (accept_language or "").split(","):
        tag, _, params = part.strip().partition(";")
        language = tag.strip().lower().split("-", 1)[0]
        q = 1.0
        if params.strip().startswith("q="):
            try:
                q = float(params.strip()[2:])
            except ValueError:
                q = 0.0
        if language in AUTHORIZE_TEXTS and q > best_q:
            best, best_q = language, q
    return best


def render_authorize_page(request_id: str, language: str) -> str:
    texts = AUTHORIZE_TEXTS.get(language, AUTHORIZE_TEXTS["en"])
    page = AUTHORIZE_HTML.replace("{{LANG}}", language if language in AUTHORIZE_TEXTS else "en")
    page = page.replace("{{REQUEST_ID}}", html.escape(request_id, quote=True))
    for key, value in texts.items():
        page = page.replace("{{" + key + "}}", html.escape(value, quote=True))
    return page


AUTHORIZE_ERROR_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>LoomStroke - Connection error</title>
<link rel="stylesheet" href="/oauth/authorize.css">
</head>
<body>
<main>
<h1>Cannot connect to LoomStroke</h1>
<p>{{MESSAGE}}</p>
</main>
</body>
</html>
"""

AUTHORIZE_CSS = """body{font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;
padding:0 1rem;line-height:1.5}
input{font-size:1.4rem;letter-spacing:.2em;width:12ch;margin:.5rem 0;display:block}
button{font-size:1rem;padding:.4rem 1.2rem}
#message{color:#b00020;min-height:1.5em}
"""

AUTHORIZE_JS = r"""(function () {
  "use strict";
  var app = document.getElementById("app");
  var requestId = app.getAttribute("data-request-id");
  var input = document.getElementById("code");
  var button = document.getElementById("submit");
  var message = document.getElementById("message");
  function show(key) {
    var text = app.getAttribute("data-msg-" + key) || app.getAttribute("data-msg-invalid");
    message.textContent = text;
  }

  function poll() {
    fetch("/oauth/authorize/status?request_id=" + encodeURIComponent(requestId),
          { cache: "no-store", credentials: "omit" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.status === "done") {
          window.location.assign(
            "/oauth/authorize/continue?request_id=" + encodeURIComponent(requestId));
        }
        else if (data.status === "awaiting_consent") { window.setTimeout(poll, 1500); }
        else { document.getElementById("wait").hidden = true;
               document.getElementById("pair").hidden = false; show("expired"); }
      })
      .catch(function () { window.setTimeout(poll, 3000); });
  }

  function submit() {
    button.disabled = true;
    message.textContent = "";
    fetch("/oauth/authorize/pair", {
      method: "POST", cache: "no-store", credentials: "omit",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ request_id: requestId, code: input.value })
    }).then(function (r) {
      if (r.status === 429) { return { status: "busy" }; }
      return r.json();
    }).then(function (data) {
      if (data.status === "awaiting_consent") {
        document.getElementById("pair").hidden = true;
        document.getElementById("wait").hidden = false;
        poll();
      } else { show(data.status); button.disabled = false; }
    }).catch(function () { show("invalid"); button.disabled = false; });
  }

  button.addEventListener("click", submit);
  input.addEventListener("keydown", function (e) { if (e.key === "Enter") { submit(); } });
  input.focus();
})();
"""

ASSETS = {
    "authorize.html": AUTHORIZE_HTML,
    "authorize_error.html": AUTHORIZE_ERROR_HTML,
    "authorize.css": AUTHORIZE_CSS,
    "authorize.js": AUTHORIZE_JS,
}
