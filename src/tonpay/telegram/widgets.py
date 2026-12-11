"""Widget HTML. Widgets run offline in Telegram's QuickJS sandbox; they talk only to this bot.

Limits (core.telegram.org/bots/widgets): HTML <= 32768 bytes and <= 4096 bytes after zlib level 9;
chat_data <= 1024 bytes; request data 1-64 bytes; answer <= 1024 bytes. Tests enforce all of them.
"""
from __future__ import annotations

import zlib

_CSS = ("<style>body{margin:0;padding:10px 12px 0}.h{color:var(--tg-theme-hint-color)}"
        ".b{display:block;width:100%;margin:8px 0}.c{font-family:ui-monospace,monospace;font-size:.85em;"
        "user-select:text;-webkit-user-select:text;white-space:pre-wrap;overflow-wrap:anywhere}</style>")

CHECKOUT_HTML = _CSS + """<div dir="rtl"><b>پرداخت TON</b><div id="a"></div><div class="h" id="r"></div>
<p id="m" class="h"></p><button id="p" class="b" hidden>پرداخت با کیف پول تلگرام</button>
<button id="c" class="b" hidden>بررسی وضعیت</button></div><script>
var W=window.TelegramWidget,busy=0;function $(i){return document.getElementById(i)}
function D(){try{return JSON.parse(W.chatData)||{}}catch(e){return{}}}
function K(r){try{return localStorage.getItem("x"+r)}catch(e){return null}}
function S(r){try{localStorage.setItem("x"+r,"1")}catch(e){}}
var L={created:"آمادهٔ پرداخت",awaiting_payment:"آمادهٔ پرداخت",submitted:"ارسال شد؛ در حال بررسی…",
pending_verification:"در حال تأیید روی بلاکچین…",confirmed:"✅ پرداخت روی بلاکچین تأیید شد",
overpaid:"✅ تأیید شد (بیش از مبلغ)",underpaid:"⚠️ پرداخت ناقص",failed:"❌ ناموفق",bounced:"↩️ برگشت خورد",
expired:"⌛ منقضی شد",manual_review:"🔎 نیازمند بررسی دستی",duplicate:"پرداخت تکراری"};
var E={checking:"پرداخت قبلی در حال بررسی است؛ کمی بعد دوباره تلاش کنید",expired:"این پرداخت منقضی شده است",
state:"این پرداخت دیگر قابل انجام نیست",not_found:"پرداخت یافت نشد",busy:"دوباره تلاش کنید"};
function F(n){n=String(n||"0");while(n.length<10)n="0"+n;var w=n.slice(0,-9).replace(/^0+(?=\\d)/,""),
f=n.slice(-9).replace(/0+$/,"");return w+(f?"."+f:"")+" TON"}
function R(){var d=D(),s=d.s||"",o=s=="created"||s=="awaiting_payment";$("a").textContent=d.a?F(d.a):"";
$("r").textContent=d.r?"کد پیگیری: "+d.r:"";$("m").textContent=L[s]||"";
if(o&&d.r&&K(d.r)){o=0;$("m").textContent="درخواست ارسال شد؛ پیش از پرداخت دوباره، وضعیت را بررسی کنید"}
$("p").hidden=!(o&&W.wallet&&!busy);$("c").hidden=!d.r||!W.viewer;
if(o&&!W.wallet)$("m").textContent="کیف پول تلگرام اینجا در دسترس نیست؛ از دکمه‌های زیر پیام استفاده کنید"}
$("p").onclick=function(){var d=D();if(!d.r||busy)return;busy=1;$("p").disabled=true;
$("m").textContent="در حال آماده‌سازی…";W.request("p:"+d.r).then(function(a){var o={};
try{o=JSON.parse(a.result||"{}")}catch(e){}if(!o.transaction)throw{code:o.error||"x"};
return W.wallet.sendTransaction(o.transaction,"s:"+d.r)}).then(function(a){S(d.r);
$("m").textContent=a.result=="pending"?"ارسال شد؛ در حال بررسی روی بلاکچین…":"وضعیت را بررسی کنید"})
.catch(function(e){var c=e&&e.code;if(c=="TIMEOUT"||c=="FAILED")S(d.r);$("m").textContent=c=="REJECTED"?"لغو شد":
c=="TIMEOUT"?"پاسخ دیر رسید؛ ممکن است پرداخت انجام شده باشد. دوباره پرداخت نکنید و وضعیت را بررسی کنید":
(E[c]||"خطا: "+(c||"نامشخص"))}).finally(function(){busy=0;$("p").disabled=false;var m=$("m").textContent;R();
if(m)$("m").textContent=m})};
$("c").onclick=function(){var d=D();W.request("q:"+d.r).then(function(a){var o={};try{o=JSON.parse(a.result||"{}")}
catch(e){}$("m").textContent=L[o.status]||E[o.error]||"—"}).catch(function(e){$("m").textContent="خطا: "+(e&&e.code)})};
W.onEvent("chatDataChanged",R);R();</script>"""

SIGN_HTML = _CSS + """<div dir="rtl"><b>تأیید کنترل کیف پول</b>
<p id="m" class="h">با امضای پیام زیر (بدون انتقال وجه) کنترل کیف پول را اثبات کنید.</p>
<div id="x" class="c" dir="ltr"></div><button id="b" class="b" hidden>امضا با کیف پول تلگرام</button></div><script>
var W=window.TelegramWidget;function $(i){return document.getElementById(i)}
function D(){try{return JSON.parse(W.chatData)||{}}catch(e){return{}}}
var M={verified:"✅ کیف پول تأیید شد",checking:"در حال بررسی امضا…",expired:"⌛ مهلت تمام شد؛ دوباره /wallets را بزنید"};
function R(){var d=D();$("x").textContent=d.t||"";$("b").hidden=!(d.s=="open"&&W.wallet);
if(d.s=="failed")$("m").textContent="❌ "+(d.e||"تأیید نشد");else if(M[d.s])$("m").textContent=M[d.s];
else if(!W.wallet)$("m").textContent="کیف پول تلگرام اینجا در دسترس نیست"}
$("b").onclick=function(){var d=D();$("b").disabled=true;W.wallet.signData({type:"text",text:d.t},"v:"+d.c)
.then(function(a){$("m").textContent=M[a.result]||"در حال بررسی امضا…"}).catch(function(e){
$("m").textContent=e&&e.code=="REJECTED"?"لغو شد":"خطا: "+(e&&e.code)}).finally(function(){$("b").disabled=false})};
W.onEvent("chatDataChanged",R);R();</script>"""


def compressed_size(html: str) -> int:
    return len(zlib.compress(html.encode("utf-8"), 9))


def check_widget(html: str) -> None:
    raw = len(html.encode("utf-8"))
    comp = compressed_size(html)
    if raw > 32768 or comp > 4096 or "\x00" in html:
        raise ValueError(f"widget exceeds limits: raw={raw} compressed={comp}")
