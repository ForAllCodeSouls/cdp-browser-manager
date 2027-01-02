"""DevTools frontend 同源注入：CSP / WS 规整 / 中文菜单 / 标签栏 / 语言 / 标头滚动。

从 main.py 抽出的纯字符串处理函数（只依赖 os / re）。main.py 通过
`from devtools_core import *` 导入，命名空间与拆分前完全一致。
"""

import os
import re
import json
import gzip
import hashlib
import atexit
import posixpath
import threading
from concurrent.futures import ThreadPoolExecutor
import logging

log = logging.getLogger("cdmp.devtools")
from collections import OrderedDict, deque

def relax_devtools_csp(text: str) -> str:
    """移除 DevTools frontend 自带的 CSP meta，使其能连 manager 同源 WS。

    Chrome 自带的 /devtools/inspector.html 内置 CSP 只放行 ws://127.0.0.1，
    通过 manager 域名访问时其 WebSocket 会被拦截。该页面只是调试工具外壳，
    不含敏感数据，WS 连接本身仍由 manager 的 key 校验；移除 CSP meta 即可
    让浏览器按默认策略加载资源与建立连接。没有 CSP meta 时原样返回。
    """
    text = re.sub(
        r"<meta\s+[^>]*http-equiv\s*=\s*[\"']Content-Security-Policy[\"'][^>]*>",
        "",
        text,
        flags=re.I,
    )
    text = inject_devtools_ws_normalizer(text)
    return text


# Chrome 158+ 的 DevTools frontend 读取地址栏 ?ws= 时会自行补 ws:// / wss://
# 前缀。若 manager 页面被浏览器缓存了旧 JS，仍会传完整的 ws://host:port/path，
# frontend 拼成 ws://ws//host... 而 DNS 解析失败、窗口一开就断。这里在返回的
# inspector.html 里注入一段最早执行的脚本：发现 ws= 带协议前缀就剥掉，并用
# replaceState 修正地址栏（frontend 从 location.search 读取）。这是后端兜底，
# 即使前端 JS 是旧缓存也能正确建连；已是新格式则原样返回。
DEVTOOLS_WS_NORMALIZER = (
    "<script>(function(){try{var u=new URL(location.href);"
    "var w=u.searchParams.get('ws');"
    "if(w&&/^wss?:\\/\\//i.test(w)){"
    "u.searchParams.set('ws',w.replace(/^wss?:\\/\\//i,''));"
    "history.replaceState(null,'',u.toString());}"
    "}catch(e){}})();</script>"
)


def inject_devtools_ws_normalizer(text: str) -> str:
    """在 inspector.html 的 <title> 后注入 ws= 参数规范化脚本（幂等）。

    Chrome inspector.html 省略了 <head> 标签，故以 <title> 为锚点；该脚本是
    普通同步脚本，早于随后 defer 的 module script 执行，能在 frontend 读取
    location.search 前完成地址栏修正。
    """
    if not text or "__cdmpWsNorm" in text:
        return text
    m = re.search(r"</title\s*>", text, flags=re.I)
    if not m:
        return text
    insert_at = m.end()
    snippet = DEVTOOLS_WS_NORMALIZER.replace("<script>", "<script>/*__cdmpWsNorm*/", 1)
    return text[:insert_at] + snippet + text[insert_at:]


# DevTools 右键「复制为 Python」注入：原生 Network 面板只有 cURL / fetch /
# PowerShell，没有 Python。DevTools frontend 是 ES module，UI/SDK 不挂全局，
# 因此不能靠外部脚本 hook；改为在同源代理 network.js 时，用唯一源码锚点把
# 两个中文菜单项插进右键菜单函数作用域内——这里 t 是 NetworkRequest，
# Ne.InspectorFrontendHost 是 DevTools 自带的复制接口，均为该作用域现成变量。
# 注入是一段自包含 IIFE，全程异常兜底；锚点随版本消失时静默跳过，原生不受影响。
DEVTOOLS_PY_ANCHOR = "this.appendCopyAsPreloadItem(o,t)"

DEVTOOLS_PY_SNIPPET = (
    "this.appendCopyAsPreloadItem(o,t),"
    "function(m,r){"
    "function q(s){return JSON.stringify(String(s==null?'':s))}"
    "function hs(){var d={},a=[];try{a=r.requestHeaders()||[]}catch(e){}"
    "a.forEach(function(x){if(x&&x.name)d[x.name]=x.value});return d}"
    "async function gen(k){var u='',me='GET',bo=null;"
    "try{u=r.url()}catch(e){}try{me=r.requestMethod||'GET'}catch(e){}"
    "try{bo=await r.requestFormData()}catch(e){}"
    "if(!u||/^(data|blob):/.test(u))return;"
    "var hj=JSON.stringify(hs(),null,2),L=['# \\u7531 DevTools \\u6293\\u5305\\u751f\\u6210'];"
    "L.push(k==='r'?'import requests':'import httpx');L.push('');"
    "L.push('url = '+q(u));L.push('headers = '+hj);if(bo)L.push('data = '+q(bo));L.push('');"
    "if(k==='r'){L.push('resp = requests.request(');L.push('  '+q(me)+', url, headers=headers'+(bo?', data=data':''));L.push(')')}"
    "else{L.push('with httpx.Client() as cl:');L.push('  resp = cl.request(');"
    "L.push('    '+q(me)+', url, headers=headers'+(bo?', data=data':''));L.push('  )')}"
    "L.push('print(resp.status_code)');L.push('print(resp.text)');"
    "try{Ne.InspectorFrontendHost.InspectorFrontendHostInstance.copyText(L.join('\\n'))}catch(e){}}"
    "m.defaultSection().appendItem('\\u590d\\u5236\\u4e3a Python (requests)',function(){gen('r')});"
    "m.defaultSection().appendItem('\\u590d\\u5236\\u4e3a Python (httpx)',function(){gen('h')})"
    "}(o,t)"
)


def inject_devtools_python_menu(text: str) -> str:
    """把中文「复制为 Python」菜单注入压缩后的 network.js（幂等）。

    仅当源码锚点恰好出现一次时替换，避免版本漂移造成误改；已注入过则原样返回。
    """
    if not text or "__cdmpyPython" in text:
        return text
    if text.count(DEVTOOLS_PY_ANCHOR) != 1:
        return text
    snippet = DEVTOOLS_PY_SNIPPET.replace("function(m,r){", "function __cdmpyPython(m,r){", 1)
    return text.replace(DEVTOOLS_PY_ANCHOR, snippet, 1)


# DevTools 窗口顶部标签栏：原生 DevTools 是启动时按 ?ws= 绑定单个目标的，
# 切换调试目标只能重新导航窗口到新的 ws（Chrome 自身换目标也是新开窗口，
# 这是前端固有限制）。这里在 inspector.html 里注入一条可折叠标签栏，列出
# 实例的所有页面标签，支持切换/新建/关闭，解决"加载了页面但 DevTools 仍连
# 着旧目标、Network 抓不到包"的问题。脚本从自身 URL 解析端口与远端前缀，
# 因此用户直接贴 inspector.html?ws=... 链接打开时同样可用；鉴权读同源
# localStorage 里的 API_KEY，语言跟随主应用的 cdpLang 并热更新。
DEVTOOLS_TAB_SNIPPET = r"""<script id="__cdmpTabSrc">/*__cdmpTabbar*/
(function(){
if(window.__cdmpTabbarReady)return;window.__cdmpTabbarReady=1;
try{
var path=location.pathname;
var pm=path.match(/(?:^|\/)(\d+)\/devtools\/inspector\.html/);
if(!pm)return;
var port=pm[1];
var rm=path.match(/^\/remote\/([^/]+)\//);
var prefix=rm?('/remote/'+rm[1]):'';
function getk(n){try{return localStorage.getItem(n)||''}catch(e){return ''}}
function wsv(){try{return new URL(location.href).searchParams.get('ws')||''}catch(e){return ''}}
function cur(){var m=wsv().match(/\/devtools\/page\/([0-9a-fA-F]{32})/);return m?m[1]:''}
var DICT={
 zh:{t:'标签页',newph:'输入网址，回车新建',c:'收起',e:'展开',x:'关闭标签',cf:'确定要关闭这个标签吗？',err:'操作失败：'},
 en:{t:'Tabs',newph:'Type URL, Enter to open',c:'Hide',e:'Show',x:'Close tab',cf:'Close this tab?',err:'Failed: '},
 ja:{t:'タブ',newph:'URL を入力して Enter',c:'閉じる',e:'表示',x:'タブを閉じる',cf:'このタブを閉じますか？',err:'失敗: '}
};
function lang(){var l=getk('cdpLang');return DICT[l]?l:'zh'}
function T(k){return DICT[lang()][k]}
async function call(u,o){o=o||{};var h={'X-API-Key':getk('cdpManagerApiKey')};if(o.body)h['Content-Type']='application/json';var r=await fetch(prefix+u,{method:o.method||'GET',headers:h,body:o.body});var j={};try{j=await r.json()}catch(e){}if(!r.ok)throw new Error(j.detail||('HTTP '+r.status));return j}
function go(tid){var w=wsv(),nw=w.replace(/\/devtools\/page\/[0-9a-fA-F]{32}/,'/devtools/page/'+tid);if(nw===w)return;var u=new URL(location.href);u.searchParams.set('ws',nw);location.assign(u.toString())}
var bar=document.createElement('div');bar.id='cdmpTabbar';
bar.style.cssText='position:fixed;top:0;left:0;right:0;height:30px;z-index:2147483647;display:flex;align-items:center;gap:5px;padding:0 8px;box-sizing:border-box;background:#202124;color:#e8eaed;font:12px/1.4 -apple-system,BlinkMacSystemFont,Segoe UI,Arial,sans-serif;box-shadow:0 1px 4px rgba(0,0,0,.45);';
var title=document.createElement('span');title.textContent=T('t');title.style.cssText='flex:none;opacity:.7;font-size:11px;';
var list=document.createElement('span');list.id='cdmpTabList';list.style.cssText='flex:1;display:flex;align-items:center;gap:3px;overflow-x:auto;white-space:nowrap;scrollbar-width:none;';
var inp=document.createElement('input');inp.type='text';inp.placeholder=T('newph');inp.style.cssText='display:none;flex:1;min-width:80px;max-width:240px;height:20px;border:1px solid #5f6368;border-radius:10px;background:#303134;color:#e8eaed;padding:0 8px;font:12px inherit;outline:none;';
var plus=document.createElement('button');plus.textContent='+';plus.title=T('t');plus.style.cssText='flex:none;width:20px;height:20px;line-height:18px;border:1px solid #5f6368;border-radius:50%;background:#303134;color:#e8eaed;cursor:pointer;font-size:15px;padding:0;';
var fold=document.createElement('button');fold.textContent=T('c');fold.style.cssText='flex:none;border:0;background:none;color:#9aa0a6;cursor:pointer;font-size:11px;padding:0 2px;';
bar.appendChild(title);bar.appendChild(list);bar.appendChild(inp);bar.appendChild(plus);bar.appendChild(fold);
var collapsed=false;
function setCollapsed(v){collapsed=v;bar.style.height=collapsed?'7px':'30px';list.style.display=collapsed?'none':'flex';title.style.display=collapsed?'none':'';plus.style.display=collapsed?'none':'';inp.style.display='none';fold.textContent=collapsed?T('e'):T('c');}
fold.onclick=function(){setCollapsed(!collapsed)};
plus.onclick=function(){inp.style.display='';inp.focus()};
inp.onkeydown=function(e){if(e.key==='Enter'){var v=inp.value.trim();inp.value='';inp.style.display='none';if(v)newTab(v)}else if(e.key==='Escape'){inp.value='';inp.style.display='none'}};
async function newTab(url){try{var d=await call('/api/devtools/'+port+'/tabs',{method:'POST',body:JSON.stringify({url:url})});if(d.id)go(d.id);else refresh()}catch(e){alert(T('err')+e.message)}}
async function closeTab(tid,c){if(!confirm(T('cf')))return;try{var d=await call('/api/devtools/'+port+'/tabs/'+tid,{method:'DELETE'});if(tid===c){var l=await call('/api/devtools/'+port+'/tabs');var a=(l.targets||[]).filter(function(x){return x.id&&x.id!==tid});if(a[0])go(a[0].id);else if(d&&d.tid)go(d.tid)}else refresh()}catch(e){alert(T('err')+e.message)}}
function render(tabs,c){list.innerHTML='';tabs.forEach(function(t){var wrap=document.createElement('span');wrap.style.cssText='flex:none;display:inline-flex;align-items:center;border-radius:4px;overflow:hidden;'+(t.id===c?'background:#3c4043;':'background:#2b2c2f;');var b=document.createElement('button');b.textContent=String(t.title||t.url||'...').slice(0,20);b.title=t.url||'';b.style.cssText='border:0;background:none;color:'+(t.id===c?'#fff':'#c8cacc')+';cursor:pointer;font-size:11px;padding:3px 6px;max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';b.onclick=function(){if(t.id!==c)go(t.id)};var x=document.createElement('span');x.textContent='\u00d7';x.title=T('x');x.style.cssText='cursor:pointer;opacity:.6;padding:0 5px;font-size:13px;';x.onclick=function(ev){ev.stopPropagation();closeTab(t.id,c)};wrap.appendChild(b);wrap.appendChild(x);list.appendChild(wrap)});}
var lastSig='';
async function refresh(){try{var d=await call('/api/devtools/'+port+'/tabs');var tabs=(d.targets||[]).filter(function(t){return t.id&&t.type==='page'});var c=cur();var sig=lang()+'|'+c+'|'+tabs.map(function(t){return t.id+':'+t.title}).join(',');if(sig===lastSig)return;lastSig=sig;render(tabs,c)}catch(e){}}
function mount(){if(!document.body){setTimeout(mount,60);return}if(!bar.isConnected)document.body.appendChild(bar);}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',mount);else mount();
setInterval(function(){mount();refresh()},2500);
window.addEventListener('storage',function(e){if(e.key==='cdpLang'){lastSig='';title.textContent=T('t');inp.placeholder=T('newph');if(!collapsed)fold.textContent=T('c');refresh()}});
refresh();
}catch(e){console.warn('CDMP tabbar unavailable',e)}
})();
</script>"""


# DevTools 界面语言热切换。
#
# 语言是怎么定的（依据本地 DevTools 前端 bundle 与 devtools-frontend 源码）：
#   entrypoints/main/main.js:
#     settingLanguage = Settings.instance().resolve(MainSettings.languageSettingDescriptor).get()
#     DevToolsLocale.instance({create:true, data:{navigatorLanguage:navigator.language, settingLanguage, ...}})
#   core/i18n/i18n.js:
#     settingLanguage === 'browserLanguage' ? locale = navigatorLanguage || 'en-US'
#                                           : locale = settingLanguage
#     （browserLanguage 分支另有 zh-CN -> zh-Hans、zh-TW -> zh-Hant 的硬映射）
#   ui/settings/settings.js:
#     languageSettingDescriptor = {name:'language', type:'enum', defaultValue:'en-US', storageType:'Synced'}
#   core/host/host.js:
#     getPreference(n, cb){ cb(window.localStorage[n]) } / setPreference(n, v){ window.localStorage[n] = v }
#
# 结论：**设置值优先**，navigator.language 只有在设置值等于 'browserLanguage' 时才生效；
# 而设置默认值就是 'en-US'，且前端持久化键名就是 localStorage['language']（storagePrefix
# 仅在以 devtools://devtools-remote|custom|bundled 加载时非空，经 manager 的 http 代理为空）。
# 所以此前只覆盖 navigator.language 的写法对默认状态无效——顶栏选中文、DevTools 仍英文，
# 浏览器还会弹「Switch DevTools to Chinese」提示条。现在两处一起写：navigator.* 供
# browserLanguage 分支与浏览器层提示条用，localStorage['language'] 供前端真正决策用。
# 注：本前端不读 lang= query（只读 can_dock/debugFrontend/firstLaunch 等），故无需对齐 lang=。
#
# locale 只在 frontend 启动时确定一次（DevToolsLocale 注释：determined once during startup
# and guaranteed to never change），所以切换语言仍必须重载 DevTools 前端；同屏页只重载右侧
# iframe，左侧抓屏/顶栏/主页面全不动。脚本必须在 devtools_app JS 之前落盘 localStorage，
# 顺带让 Settings 的首次迁移（syncedStorage 无 'language' 时写入 'browserLanguage'）不再
# 覆盖我们的值。整段幂等（同样入参重复执行结果一致）、全程 try/catch、无 cdmp_lang 直接返回
# 零副作用。
#
# 序列化格式（frontend-fixer 实地取证，.workbuddy/output/audit/devtools-fix/）：
# SettingsStorage 落盘的值是 **JSON 序列化后的字符串**——DevTools 自写的默认值实测为
# `"browserLanguage"`（带双引号），读取时走 JSON.parse。裸写 zh-Hans 会在 parse 失败后
# 被迁移覆盖回 `"browserLanguage"`，界面仍是英文；必须写 JSON.stringify(dtv)，
# 即 `"zh-Hans"`（含引号）。实测改用 JSON 写法后首次加载 UI 即中文，且不再被覆盖。
DEVTOOLS_LANG_SNIPPET = r"""<script id="__cdmpLang">/*__cdmpLang*/
(function(){
try{
var q=new URLSearchParams(location.search);
var lang=q.get('cdmp_lang');
if(!lang)return;
var navMap={zh:'zh-CN',en:'en-US',ja:'ja',ko:'ko-KR',ru:'ru',de:'de-DE',fr:'fr-FR',es:'es-ES'};
var dtMap={zh:'zh-Hans',en:'en-US',ja:'ja',ko:'ko',ru:'ru',de:'de',fr:'fr',es:'es'};
var nav=navMap[lang]||lang;
var dtv=dtMap[lang]||lang;
try{Object.defineProperty(navigator,'language',{get:function(){return nav},configurable:true});}catch(e1){}
try{Object.defineProperty(navigator,'languages',{get:function(){return [nav]},configurable:true});}catch(e2){}
try{window.localStorage.setItem('language',JSON.stringify(dtv));}catch(e3){}
}catch(e){}
})();
</script>"""


def inject_devtools_lang(text: str) -> str:
    """在 inspector.html 的 <title> 后注入语言覆盖脚本（幂等）。"""
    if not text or "__cdmpLang" in text:
        return text
    m = re.search(r"</title\s*>", text, flags=re.I)
    if not m:
        return text
    return text[: m.end()] + DEVTOOLS_LANG_SNIPPET + text[m.end() :]


# 标头（Headers）页长值横向滚动：Chrome 原生 DevTools 的 .header-value 用
# word-break:break-all + white-space:pre-wrap，长 URL 会折成十几行。载荷页用
# DataGrid 天生带横向滚动条，观感不一致。这里注入 CSS（!important 覆盖前端
# 运行时内联的 <style>）把标头行改成 flex + nowrap，让超长值出横向滚动条。
# 该样式由 network.js 在渲染时以内联 <style> 注入（无 !important、非 Shadow
# DOM），故文档级 <style> + !important 即可稳定覆盖。不改写 DOM、不 hook 原生
# 方法，纯样式覆盖，与已废弃的自研增强面板划清界限。
DT_HEADER_SCROLL_ENABLED = os.environ.get("DT_HEADER_SCROLL", "1") != "0"
DEVTOOLS_HEADER_SCROLL_CSS = (
    ".tree-outline .row{display:flex!important;align-items:flex-start!important;"
    "overflow-x:auto!important;overflow-y:hidden!important}"
    ".tree-outline .header-name{flex:0 0 auto!important;white-space:nowrap!important}"
    ".tree-outline .header-value{flex:1 1 auto!important;min-width:0!important;"
    "white-space:nowrap!important;word-break:normal!important;overflow-wrap:normal!important}"
)
DEVTOOLS_HEADER_SCROLL_SNIPPET = (
    '<style id="__cdmpHeaderScroll">/*__cdmpHeaderScroll*/'
    + DEVTOOLS_HEADER_SCROLL_CSS
    + "</style>"
)


def inject_devtools_headers_scroll(text: str) -> str:
    """在 inspector.html 的 <title> 后注入标头横向滚动样式（幂等、可关闭）。"""
    if not DT_HEADER_SCROLL_ENABLED or not text or "__cdmpHeaderScroll" in text:
        return text
    m = re.search(r"</title\s*>", text, flags=re.I)
    if not m:
        return text
    return text[: m.end()] + DEVTOOLS_HEADER_SCROLL_SNIPPET + text[m.end() :]

# ---------- CDP 事件回放缓存（DevTools 断线/切标签后恢复 Network/Console 数据）----------
# 原生 DevTools 的数据存在前端内存中，WS 一断、iframe 一重载（切标签必然重载）
# 数据即清空。这里在 cdp_devtools_ws 透传路径上「边收边缓存」可回放事件，新连接
# 建立且前端发出 Network.enable 后补发，让前端按标准事件流程重建请求/日志列表。
# 无法回放响应体（Chrome 可能已释放），但列表不再为空——核心诉求是「连上别空」。
DT_EVENT_REPLAY_ENABLED = os.environ.get("DT_EVENT_REPLAY", "1") != "0"
DT_EVENT_CACHE_MAX = int(os.environ.get("DT_EVENT_CACHE_MAX", "400"))  # 每目标事件数
DT_WS_HEARTBEAT_ENABLED = os.environ.get("DT_WS_HEARTBEAT", "1") != "0"
DT_WS_HEARTBEAT_INTERVAL = int(os.environ.get("DT_WS_HEARTBEAT_INTERVAL", "20"))  # 秒
# 只缓存能重建列表的事件；体积大的（如 requestWillBeSentExtraInfo 含全部 header）
# 按需保留，默认纳入以还原完整请求信息。
DT_REPLAY_METHODS = frozenset({
    "Network.requestWillBeSent",
    "Network.responseReceived",
    "Network.loadingFinished",
    "Network.loadingFailed",
    "Network.dataReceived",
    "Network.requestWillBeSentExtraInfo",
    "Network.responseReceivedExtraInfo",
    "Runtime.consoleAPICalled",
    "Runtime.exceptionThrown",
    "Log.entryAdded",
})
_dt_event_cache: "OrderedDict[tuple, deque]" = OrderedDict()
_dt_event_lock = threading.Lock()
# 每目标骨架索引（M-35）：requestId -> 首个 requestWillBeSent 原始帧。
# OrderedDict 按 LRU 淘汰，防长会话下骨架条数无限增长（上限 = 2×事件缓存）。
_dt_event_skeleton: "dict[tuple, OrderedDict]" = {}
_DT_EVENT_SKELETON_MAX = DT_EVENT_CACHE_MAX * 2
# 目标（key=port+tid）总数上限：单 key 内部有 400 条上限，但 key 本身原先无界。
# DevTools 每切一次标签/每开一个新页面就是一个新 tid，长期运行下旧 key 永不释放，
# 每个 key 又各带一份 400 帧事件 + 骨架，属于慢速内存泄漏。按 LRU 淘汰最久未用的
# 目标（与资产缓存 DT_ASSET_CACHE_MAX 同一思路，保持容量控制口径一致）。
DT_TARGET_KEY_MAX = int(os.environ.get("DT_TARGET_KEY_MAX", "64"))


def _dt_event_key(port: int, tid: str) -> tuple:
    return (port, tid)


def _dt_event_put(key: tuple, raw: str) -> None:
    """缓存一条可回放的 CDP 事件帧（原始 JSON 文本）。

    骨架语义（不变）：每个 requestId 至少保留 requestWillBeSent——但不再在满队
    时全量扫描 deque 逐条 json.loads（旧实现 O(n)×每帧，400 条 × 高频帧是泵线程
    CPU 主项，且全程持 _dt_event_lock 阻塞 flush 快照）。改为按 requestId 维护
    O(1) 骨架索引（M-35），重放时把 deque 里已不存在的骨架补进快照头部。
    """
    rid = None
    try:
        m = json.loads(raw)
        if isinstance(m, dict) and m.get("method") == "Network.requestWillBeSent":
            rid = str((m.get("params") or {}).get("requestId") or "")
    except Exception:
        rid = None
    with _dt_event_lock:
        d = _dt_event_cache.get(key)
        if d is None:
            d = deque(maxlen=DT_EVENT_CACHE_MAX)
            _dt_event_cache[key] = d
        _dt_event_cache.move_to_end(key)  # LRU：最近活跃目标排到队尾
        d.append(raw)
        if rid:
            skel = _dt_event_skeleton.setdefault(key, OrderedDict())
            if rid not in skel:
                skel[rid] = raw  # 只记首发，重定向产生的后续 requestWillBeSent 不覆盖
                skel.move_to_end(rid)  # OrderedDict LRU：老会话的骨架先被淘汰
                while len(skel) > _DT_EVENT_SKELETON_MAX:
                    skel.popitem(last=False)
        # 目标数超上限时淘汰最久未用的目标，连它的骨架一起丢，避免 key 无界增长。
        while len(_dt_event_cache) > DT_TARGET_KEY_MAX:
            old_key, _ = _dt_event_cache.popitem(last=False)
            if old_key != key:
                _dt_event_skeleton.pop(old_key, None)
    # 落盘钩子在缓存锁外调用（flush 会重新拿缓存锁做快照，锁内调会死锁）。
    _dt_persist_mark_dirty()


def _dt_event_replay(key: tuple) -> list:
    """取出当前快照用于补发（不清空——同目标多次重连仍可恢复）。

    deque 里已不存在的骨架帧（requestWillBeSent）从索引补到头部（M-35），
    保证重连后列表里每个 requestId 仍能看到请求骨架。set 去重一次构建，
    骨架上限 _DT_EVENT_SKELETON_MAX，重放仅在重连时发生，无热路径成本。
    """
    with _dt_event_lock:
        d = list(_dt_event_cache.get(key) or ())
        if key in _dt_event_cache:
            _dt_event_cache.move_to_end(key)  # 重放也算一次使用，避免活跃目标被 LRU 误淘汰
        skel = _dt_event_skeleton.get(key)
        if not skel:
            return d
        present = set(d)
        missing = [raw for raw in skel.values() if raw not in present]
        return missing + d


def _dt_event_clear(key: tuple) -> None:
    with _dt_event_lock:
        _dt_event_cache.pop(key, None)
        _dt_event_skeleton.pop(key, None)
    _dt_persist_mark_dirty()  # 清了就置脏，由后台线程落盘，避免重启后恢复陈旧缓存


def dt_purge_port(port: int) -> int:
    """实例销毁时清掉该端口名下所有目标的回放/body 缓存，返回清掉的 key 数。

    缓存 key 是 (port, tid)：容器销毁后端口会被重新分配，旧 tid 的帧再也不可能
    被读到（新实例是新 target id），留着只是白占内存。端口号本身可能被新实例复用，
    所以按「port 相等」整体清，避免旧实例的 Network 列表串到新实例上。
    """
    n = 0
    # debug_port 来自 instances.json / 实例字典，存量数据可能是字符串；缓存 key
    # 一律是 int 端口，不归一化就会永远匹配不上，等于什么都没清。
    try:
        port = int(port)
    except (TypeError, ValueError):
        return 0
    with _dt_event_lock:
        for k in [k for k in _dt_event_cache if isinstance(k, tuple) and k and k[0] == port]:
            _dt_event_cache.pop(k, None)
            n += 1
        for k in [k for k in _dt_event_skeleton if isinstance(k, tuple) and k and k[0] == port]:
            _dt_event_skeleton.pop(k, None)
    with _dt_body_lock:
        for k in [k for k in _dt_body_cache if isinstance(k, tuple) and k and k[0] == port]:
            _dt_body_cache.pop(k, None)
            n += 1
    with _dt_asset_lock:
        for k in [k for k in _dt_asset_cache if isinstance(k, tuple) and k and k[0] == port]:
            _dt_asset_cache.pop(k, None)
    if n:
        _dt_persist_mark_dirty()
    return n


def _dt_event_is_replayable(raw: str) -> bool:
    """判断一帧是否为可回放事件（文本帧 + method 在白名单）。"""
    try:
        msg = json.loads(raw)
    except Exception:
        return False
    return isinstance(msg, dict) and msg.get("method") in DT_REPLAY_METHODS


# ---------- Response body 缓存（解决回放后 getResponseBody 为空）----------
# 原生 DevTools 重连后列表由事件回放重建，但点开某条请求调 getResponseBody 时，
# Chrome 可能已释放该响应体，返回空。这里在连接存活期间被动缓存前端实际取过的
# body（按 requestId），重连后前端再取同一 requestId 时由代理直接回填缓存。
DT_BODY_CACHE_ENABLED = os.environ.get("DT_BODY_CACHE", "1") != "0"
DT_BODY_CACHE_MAX = int(os.environ.get("DT_BODY_CACHE_MAX", "120"))  # 每目标条数
_dt_body_cache: "OrderedDict[tuple, OrderedDict]" = OrderedDict()
_dt_body_lock = threading.Lock()


def _dt_body_put(key: tuple, request_id: str, body_obj: dict) -> None:
    """缓存一个 getResponseBody 响应（含 body / base64Encoded）。"""
    if not request_id or not isinstance(body_obj, dict):
        return
    if "body" not in body_obj:
        return
    with _dt_body_lock:
        d = _dt_body_cache.get(key)
        if d is None:
            d = OrderedDict()
            _dt_body_cache[key] = d
        _dt_body_cache.move_to_end(key)  # 与事件缓存同口径：目标级 LRU
        d[request_id] = body_obj
        d.move_to_end(request_id)
        while len(d) > DT_BODY_CACHE_MAX:
            d.popitem(last=False)
        while len(_dt_body_cache) > DT_TARGET_KEY_MAX:
            old_key, _ = _dt_body_cache.popitem(last=False)
            if old_key == key:  # 只会有一个 key，放回去避免自己淘汰自己
                _dt_body_cache[key] = d
                break
    _dt_persist_mark_dirty()


def _dt_body_get(key: tuple, request_id: str):
    """取缓存的 body；命中后上移，保持 LRU。"""
    if not request_id:
        return None
    with _dt_body_lock:
        d = _dt_body_cache.get(key)
        if not d or request_id not in d:
            return None
        d.move_to_end(request_id)
        return d[request_id]


def _dt_body_clear(key: tuple) -> None:
    with _dt_body_lock:
        _dt_body_cache.pop(key, None)
    _dt_persist_mark_dirty()


# ---------- 缓存落盘（manager 重启后事件 / body 不丢）----------
# 事件与 body 缓存原本只在内存：manager 容器重建或进程重启后全部清零，
# 重连 DevTools 列表又空了——正是「连上别空」诉求的最后一个盲区。这里把
# 两份缓存节流写进 DATA_DIR / dt_cache.json（原子替换），启动时恢复。
# - 写盘在缓存锁外做快照，不阻塞事件透传热路径；两次落盘间隔默认 10 秒。
# - 单个 body 超过 DT_PERSIST_MAX_BODY_BYTES 不落盘，防止响应体撑爆文件。
# - 目标数（port+tid）超过 DT_PERSIST_MAX_TARGETS 只保留最新的，实例重建
#   产生的陈旧端口不会无限堆积。
import sys as _sys
import time as _time

DT_PERSIST_ENABLED = os.environ.get("DT_PERSIST", "1") != "0"
DT_PERSIST_INTERVAL = float(os.environ.get("DT_PERSIST_INTERVAL", "10"))  # 秒
DT_PERSIST_MAX_TARGETS = int(os.environ.get("DT_PERSIST_MAX_TARGETS", "24"))
DT_PERSIST_MAX_BODY_BYTES = int(os.environ.get("DT_PERSIST_MAX_BODY_BYTES", str(512 * 1024)))
# M-45：落盘预算里外层结构/时间戳的粗估开销，支持环境变量覆盖。
DT_PERSIST_META_BUDGET = max(0, int(os.environ.get("DT_PERSIST_META_BUDGET", "256")))
# dt_cache.json 总字节预算（B-15）：默认 32MB；超预算时从最旧 target 开始先丢
# body、再丢事件，防止高频抓包把缓存文件撑到数百 MB 拖垮磁盘。
DT_CACHE_DISK_MAX = int(os.environ.get("DT_CACHE_DISK_MAX", str(32 * 1024 * 1024)))
# 恢复时可接受的最大缓存文件（落盘预算的两倍，留出格式膨胀余量）。
DT_RESTORE_MAX_BYTES = max(DT_CACHE_DISK_MAX * 2, 1024 * 1024)
DT_FLUSH_POLL_SEC = float(os.environ.get("DT_FLUSH_POLL_SEC", "0.5"))
_DT_PERSIST_PATH = None  # 惰性解析 DATA_DIR（见 _dt_persist_path）
_dt_persist_lock = threading.Lock()
# 串行化「写临时文件 + 原子替换」：后台刷盘线程与 atexit 退出刷盘可能并发调用，
# 共用同一个 .tmp 会互相截断写出半个文件。
_dt_persist_io_lock = threading.Lock()
_dt_persist_dirty = [False]
_dt_persist_last = [0.0]


if __package__:
    from .deps import get_deps as _dt_get_deps
else:
    from deps import get_deps as _dt_get_deps

# M-46：显式依赖边界（详见 deps.py）。
REQUIRED_DEPS = ("DATA_DIR", "_read_bounded")

# M-47：静默吞异常计数 + debug 留痕（不改变控制流）。
SWALLOWED_ERRORS: "dict[str, int]" = {}


def _note_swallowed(where: str, exc=None) -> None:
    SWALLOWED_ERRORS[where] = SWALLOWED_ERRORS.get(where, 0) + 1
    try:
        log.debug("已忽略异常 [%s]: %s", where, exc)
    except Exception:
        pass


def _m():
    """兼容层：优先用 main 显式绑定的受限依赖视图，未绑定时回退旧反射。"""
    deps = _dt_get_deps(_sys.modules[__name__])
    if deps is not None:
        return deps
    return _sys.modules.get("app.main") or _sys.modules["main"]


def _dt_persist_path():
    global _DT_PERSIST_PATH
    if _DT_PERSIST_PATH is None:
        _DT_PERSIST_PATH = _m().DATA_DIR / "dt_cache.json"
    return _DT_PERSIST_PATH


def _dt_persist_key(key: tuple) -> str:
    return f"{key[0]}:{key[1]}"


def _dt_persist_parse_key(text: str):
    try:
        port, tid = text.split(":", 1)
        return (int(port), tid)
    except Exception:
        return None


def _dt_persist_mark_dirty() -> None:
    """put 后调用：只置脏标记（B-15）。

    旧实现每 10 秒在事件泵线程里同步 json.dumps 全量快照，高流量时磁盘 IO
    直接卡住事件转发。现在热路径只置位，落盘由后台 flush 线程按间隔执行。
    """
    if not DT_PERSIST_ENABLED:
        return
    with _dt_persist_lock:
        _dt_persist_dirty[0] = True


def _dt_persist_flush_if_due() -> bool:
    """脏且到间隔才落一次盘（快照在锁外序列化）。供后台线程与测试直接调用。"""
    with _dt_persist_lock:
        if not _dt_persist_dirty[0]:
            return False
        if _time.monotonic() - _dt_persist_last[0] < DT_PERSIST_INTERVAL:
            return False
        _dt_persist_dirty[0] = False
        _dt_persist_last[0] = _time.monotonic()
    ok = _dt_persist_flush_now()
    if not ok:
        # 落盘失败（磁盘满/目录不可写）：脏标记放回去，下次轮询继续重试，
        # 否则本轮数据要等到下一次 put 才会再尝试写盘。
        with _dt_persist_lock:
            _dt_persist_dirty[0] = True
    return ok


def _dt_persist_flush_loop() -> None:
    """后台 flush 线程：轮询脏标记，到间隔就落盘，绝不占用事件泵线程。"""
    while True:
        _time.sleep(DT_FLUSH_POLL_SEC)
        try:
            _dt_persist_flush_if_due()
        except Exception as e:
            log.warning("DevTools 缓存后台落盘异常: %s", e)


def _dt_persist_flush_now() -> bool:
    """把当前缓存快照原子写入 dt_cache.json。返回是否写入成功。

    受 DT_CACHE_DISK_MAX 字节预算约束：从最新的 target 往旧逐个塞入（先事件、
    后 body），超出预算的 target 直接丢弃——最旧的数据最先被丢，
    文件大小有硬上限。预算按最终 UTF-8 字节数计（而非字符数），多字节内容不会
    突破磁盘上限；落盘过程串行化并使用独立临时文件，避免退出刷盘与后台刷盘
    同时写同一个 .tmp。
    """
    try:
        if not (_sys.modules.get("app.main") or _sys.modules.get("main")):
            # 单独 import 本模块（单测 / 工具脚本）时没有 DATA_DIR，落盘无从谈起：
            # 静默跳过，避免后台线程/atexit 刷一条伪失败日志。
            return False
        with _dt_event_lock:
            events = {k: list(v) for k, v in _dt_event_cache.items()}
            skeletons = {k: dict(v) for k, v in _dt_event_skeleton.items() if k in _dt_event_cache}
        with _dt_body_lock:
            bodies = {k: dict(v) for k, v in _dt_body_cache.items()}
        ev_items = list(events.items())[-DT_PERSIST_MAX_TARGETS:]
        bd_items = list(bodies.items())[-DT_PERSIST_MAX_TARGETS:]

        def _cost(obj) -> int:
            try:
                return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
            except Exception:
                return DT_CACHE_DISK_MAX + 1  # 序列化失败的内容视为超预算

        def _clean_bodies(m):
            clean = {}
            for rid, obj in (m or {}).items():
                try:
                    if len(json.dumps(obj, ensure_ascii=False).encode("utf-8")) <= DT_PERSIST_MAX_BODY_BYTES:
                        clean[rid] = obj
                except Exception as e:
                    _note_swallowed("dt_persist.body_serialize", e)
                    continue
            return clean

        ev_map = dict(ev_items)
        bd_map = {k: _clean_bodies(v) for k, v in bd_items}
        seen = set(ev_map)
        keys = list(ev_map) + [k for k in bd_map if k not in seen]
        keys.reverse()  # 新 -> 旧：预算不足时最旧的先被丢
        used = DT_PERSIST_META_BUDGET  # 外层结构 / 时间戳等元数据的粗估开销
        ev_out, bd_out, sk_out = {}, {}, {}
        for k in keys:
            frames = ev_map.get(k)
            if frames is not None:
                cost = _cost(frames)
                if used + cost <= DT_CACHE_DISK_MAX:
                    ev_out[_dt_persist_key(k)] = frames
                    used += cost
                    # 只持久化「已被挤出队列」的骨架首帧：仍在队列里的帧恢复时会重建，
                    # 不重复占预算；否则重启后这些请求的 requestWillBeSent 会丢。
                    raw_frames = set(frames)
                    extra = {}
                    for rid, raw in (skeletons.get(k) or {}).items():
                        if isinstance(raw, str) and raw not in raw_frames:
                            extra[str(rid)] = raw
                    if extra:
                        ecost = _cost(extra)
                        if used + ecost <= DT_CACHE_DISK_MAX:
                            sk_out[_dt_persist_key(k)] = extra
                            used += ecost
            clean = bd_map.get(k)
            if clean is not None:
                cost = _cost(clean)
                if used + cost <= DT_CACHE_DISK_MAX:
                    bd_out[_dt_persist_key(k)] = clean
                    used += cost
        payload = {"v": 1, "ts": _time.time(), "events": ev_out, "bodies": bd_out,
                   "skeletons": sk_out}
        path = _dt_persist_path()
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with _dt_persist_io_lock:
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, path)  # 原子替换：断电不会留下半个文件
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:
                    pass
        return True
    except Exception as e:
        log.warning("DevTools 缓存落盘失败: %s", e)
        return False


# 模块级启动（与 main 的后台循环一致）：测试以 Thread.start 打桩方式导入时
# 线程不会真正运行，直接调用 _dt_persist_flush_if_due / _dt_persist_flush_now 即可。
threading.Thread(target=_dt_persist_flush_loop, daemon=True, name="dt-persist-flush").start()
# daemon 线程不保证跑完最后一轮，进程退出前强制落盘一次（幂等）。
atexit.register(_dt_persist_flush_now)


def _dt_persist_restore() -> int:
    """启动时从磁盘恢复缓存，返回恢复的目标数。"""
    if not DT_PERSIST_ENABLED:
        return 0
    try:
        path = _dt_persist_path()
        if not path.exists():
            return 0
        # 恢复前按文件大小设上限：损坏/异常膨胀的文件不应整份读进内存。
        try:
            if path.stat().st_size > DT_RESTORE_MAX_BYTES:
                log.warning("DevTools 缓存文件过大（%d 字节），跳过恢复", path.stat().st_size)
                return 0
        except OSError:
            return 0
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            log.warning("DevTools 缓存顶层结构异常（%s），跳过恢复",
                        type(data).__name__)
            return 0
    except Exception as e:
        log.warning("DevTools 缓存恢复失败: %s", e)
        return 0
    n = 0
    # 存量 dt_cache.json 的 events/bodies 可能是非 dict 脏数据（历史版本或
    # 手工编辑），.items() 会抛 AttributeError；由于本函数在模块 import 时
    # 无条件调用，异常会直接导致服务启动失败。这里做容器级守卫。
    events = data.get("events")
    bodies = data.get("bodies")
    skeletons = data.get("skeletons")
    if not isinstance(events, dict):
        events = {}
    if not isinstance(bodies, dict):
        bodies = {}
    if not isinstance(skeletons, dict):
        skeletons = {}
    for k, frames in events.items():
        key = _dt_persist_parse_key(k)
        if not key or not isinstance(frames, list):
            continue
        with _dt_event_lock:
            d = deque(maxlen=DT_EVENT_CACHE_MAX)
            skel = OrderedDict()
            for raw in frames[-DT_EVENT_CACHE_MAX:]:
                if isinstance(raw, str):
                    d.append(raw)
                    # 重建骨架索引（M-35）：从持久化帧里找回各 requestId 的首发
                    try:
                        m2 = json.loads(raw)
                        if (isinstance(m2, dict)
                                and m2.get("method") == "Network.requestWillBeSent"):
                            rid = str((m2.get("params") or {}).get("requestId") or "")
                            if rid and rid not in skel:
                                skel[rid] = raw
                    except Exception as e:
                        _note_swallowed("dt_persist.skeleton_parse", e)
            # 补回持久化的骨架首帧（已被队列挤出的 requestWillBeSent）
            extra = skeletons.get(k)
            if isinstance(extra, dict):
                for rid, raw in extra.items():
                    if not isinstance(raw, str) or str(rid) in skel:
                        continue
                    try:
                        mm = json.loads(raw)
                    except Exception as e:
                        _note_swallowed("dt_persist.skeleton_parse", e)
                        continue
                    if isinstance(mm, dict) and mm.get("method") == "Network.requestWillBeSent":
                        skel[str(rid)] = raw
            _dt_event_cache[key] = d
            if skel:
                _dt_event_skeleton[key] = skel
        n += 1
    for k, m in bodies.items():
        key = _dt_persist_parse_key(k)
        if not key or not isinstance(m, dict):
            continue
        with _dt_body_lock:
            d = OrderedDict()
            for rid, obj in list(m.items())[-DT_BODY_CACHE_MAX:]:
                if isinstance(obj, dict):
                    d[rid] = obj
            _dt_body_cache[key] = d
    return n


# DevTools 前端 WS 状态上报：原生前端自己 new WebSocket 连 CDP，父页面（同屏壳）
# 无从得知连接死活。这里在 inspector.html 里轻量包装 window.WebSocket（继承原生，
# 保持 instanceof / 行为一致），把 open/close 通过 postMessage 报给父窗口。
# 父窗口据此在「回前台且已断线」时自动重载右侧 iframe 重新建连，消除断线弹窗。
DT_WS_WATCH_ENABLED = os.environ.get("DT_WS_WATCH", "1") != "0"
DEVTOOLS_WS_WATCH_SNIPPET = r"""<script id="__cdmpWsWatch">/*__cdmpWsWatch*/
(function(){
try{
if(parent===window)return;  // 只在 iframe 内上报，直链顶层无需
var Base=window.WebSocket;
var tracked=[];
// 导航代次：同屏壳每次重载 iframe 都会换 cdmp_nav，随消息带回供父页丢弃旧文档的迟到上报。
var navTok='';try{navTok=new URLSearchParams(location.search).get('cdmp_nav')||''}catch(e){}
function report(state){try{parent.postMessage({__cdmpWs:state,__cdmpNav:navTok},'*')}catch(e){}}
var Watched=function(url,protocols){
  var ws=arguments.length>1?new Base(url,protocols):new Base(url);
  try{
    tracked.push(ws);
    ws.addEventListener('open',function(){report('open')});
    ws.addEventListener('close',function(){report('close')});
  }catch(e){}
  return ws;
};
Watched.prototype=Base.prototype;
Watched.CONNECTING=Base.CONNECTING;Watched.OPEN=Base.OPEN;
Watched.CLOSING=Base.CLOSING;Watched.CLOSED=Base.CLOSED;
window.WebSocket=Watched;
// 浏览器冻结标签页时不会发 close 事件，回前台时主动核验 readyState 补报。
document.addEventListener('visibilitychange',function(){
  if(document.visibilityState!=='visible')return;
  for(var i=0;i<tracked.length;i++){
    try{if(tracked[i].readyState===Base.CLOSED){report('close');break}}catch(e){}
  }
});
}catch(e){}
})();
</script>"""


def inject_devtools_ws_watch(text: str) -> str:
    """在 inspector.html 的 <title> 后注入 WS 状态上报脚本（幂等、可关闭）。"""
    if not DT_WS_WATCH_ENABLED or not text or "__cdmpWsWatch" in text:
        return text
    m = re.search(r"</title\s*>", text, flags=re.I)
    if not m:
        return text
    return text[: m.end()] + DEVTOOLS_WS_WATCH_SNIPPET + text[m.end() :]


def inject_devtools_tabbar(text: str) -> str:
    """在 inspector.html 的 <title> 后注入顶部标签栏脚本（幂等）。"""
    if not text or "__cdmpTabbar" in text:
        return text
    m = re.search(r"</title\s*>", text, flags=re.I)
    if not m:
        return text
    return text[: m.end()] + DEVTOOLS_TAB_SNIPPET + text[m.end() :]



# ---------- DevTools 前端静态资源缓存 ----------
# DevTools frontend 的资源内容由 Chrome 内核版本决定，同一实例生命周期内不变。
# 首次加载需经 manager → 容器内网逐文件拉取（大模块 400~800KB，几十个），
# 单文件 0.1~0.7s 累加成明显等待。这里做进程内 LRU 缓存 + gzip + ETag，
# 并在打开同屏页时后台预热入口链，让二次打开与切标签几乎瞬时。
DT_ASSET_CACHE_MAX = int(os.environ.get("DT_ASSET_CACHE_MAX", "768"))  # 缓存文件数（首屏约 184）
DT_ASSET_GZIP_MIN = 512  # 小于此值不压缩
DT_PRECORE_MAX = 400  # 预热依赖图上限，防止异常入口无限展开
# value = (final_bytes, gz_bytes | None, ctype, etag)
#   final_bytes：已完成注入、可直接返回的字节（命中时零 CPU）
#   gz_bytes：预压缩版本，命中且客户端接受 gzip 时直接返回（不在请求路径压缩）
#   HTML 按 (bare,) 变体缓存：注入随 cdmp_bare 变化，cdmp_lang 由前端脚本读 URL，
#   不影响注入字节；静态资源 variant=()。
_dt_asset_cache: "OrderedDict[tuple, tuple]" = OrderedDict()
_dt_asset_lock = threading.Lock()
_IMPORT_RE = re.compile(
    r'(?:from|import)\s*["\']([^"\']+)["\']|import\s*\(\s*["\']([^"\']+)["\']\s*\)'
)


def _dt_asset_key(port: int, cid: str, rest: str, variant: tuple) -> tuple:
    # 带容器 ID：实例重建后同端口不会命中旧内核版本的资源。
    return (port, cid, rest, variant)


def _dt_asset_get(port: int, cid: str, rest: str, variant: tuple):
    key = _dt_asset_key(port, cid, rest, variant)
    with _dt_asset_lock:
        val = _dt_asset_cache.get(key)
        if val is None:
            return None
        _dt_asset_cache.move_to_end(key)
        return val


def _dt_asset_put(port: int, cid: str, rest: str, variant: tuple, entry: tuple) -> None:
    key = _dt_asset_key(port, cid, rest, variant)
    with _dt_asset_lock:
        _dt_asset_cache[key] = entry
        _dt_asset_cache.move_to_end(key)
        while len(_dt_asset_cache) > DT_ASSET_CACHE_MAX:
            _dt_asset_cache.popitem(last=False)


def _dt_asset_etag(raw: bytes) -> str:
    return '"' + hashlib.sha256(raw).hexdigest()[:24] + '"'


def _dt_prepare(raw: bytes, ctype: str, rest: str, bare: bool) -> tuple:
    """回源字节 → (final, gz, ctype, etag)。同步函数，只在工作线程调用。"""
    final = raw
    if raw and "html" in ctype.lower():
        text = raw.decode("utf-8", "replace")
        text = relax_devtools_csp(text)
        if rest == "inspector.html":
            text = inject_devtools_lang(text)
            text = inject_devtools_headers_scroll(text)
            text = inject_devtools_ws_watch(text)
        if not bare:
            text = inject_devtools_tabbar(text)
        final = text.encode("utf-8")
    elif raw and (rest.endswith("/network.js") or rest == "network.js"):
        text = raw.decode("utf-8", "replace")
        injected = inject_devtools_python_menu(text)
        if injected != text:
            final = injected.encode("utf-8")
    etag = _dt_asset_etag(final) if final else ""
    gz = None
    if final and len(final) >= DT_ASSET_GZIP_MIN and ctype.lower().startswith(
        ("text/", "application/javascript", "application/json")
    ):
        gz = gzip.compress(final, compresslevel=6)
    return (final, gz, ctype, etag)


def _dt_fetch(ip: str, rest: str):
    """回源拉一个 DevTools 资源，返回 (raw, ctype)；失败返回 None。"""
    import urllib.request

    try:
        req = urllib.request.Request(f"http://{ip}:9222/devtools/{rest}", method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            # 响应体大小上限（M-36）：超限按回源失败处理（跳过缓存），main._read_bounded
            return _m()._read_bounded(resp), resp.headers.get("Content-Type", "application/octet-stream")
    except Exception as e:
        log.debug("DevTools 回源失败 %s: %s", rest, e)
        return None


# 预热入口：从 inspector.js 出发 BFS 解析 ES module 的 import/export 相对路径，
# 动态发现整棵依赖树（实测约 184 个模块，覆盖首屏全部面板）。旧版仅预热 10 个
# 固定文件，其余靠浏览器请求时逐个回源，是首次打开慢的主因。
DT_PRECORE = ("entrypoints/inspector/inspector.js", "inspector.html")


def _dt_discover(port: int, cid: str, ip: str, bare: bool) -> int:
    """BFS 发现并预热整棵模块依赖树，返回成功缓存的文件数。失败静默。

    注意：seen 在主线程维护、one() 在工作线程只读，deps 合并回主线程后再入队，
    避免并发改 set 导致竞态；同一批次内可能有重复引用，put 幂等覆盖即可。
    """
    seen = set()
    queue = list(DT_PRECORE)
    ok = 0

    def one(rest: str):
        got = _dt_fetch(ip, rest)
        if not got:
            return False, []
        raw, ctype = got
        variant = (bare,) if "html" in ctype.lower() else ()
        _dt_asset_put(port, cid, rest, variant, _dt_prepare(raw, ctype, rest, bare))
        deps = []
        if rest.endswith(".js") or "javascript" in ctype.lower():
            text = raw.decode("utf-8", "replace")
            for m in _IMPORT_RE.finditer(text):
                ref = m.group(1) or m.group(2)
                if not ref or not ref.endswith((".js", ".css")):
                    continue
                dep = posixpath.normpath(
                    posixpath.join(posixpath.dirname(rest), ref)
                )
                if not dep.startswith("..") and dep not in seen:
                    deps.append(dep)
        return True, deps

    while queue and len(seen) < DT_PRECORE_MAX:
        batch = []
        for rest in queue:
            if len(seen) >= DT_PRECORE_MAX:
                break  # 入队时即截断到剩余额度：单层依赖过多不得整批超过预热上限
            if rest not in seen:
                seen.add(rest)
                batch.append(rest)
        if not batch:
            break
        queue = []
        try:
            with ThreadPoolExecutor(max_workers=16) as pool:
                for fetched, deps in pool.map(one, batch):
                    queue.extend(deps)
                    ok += 1 if fetched else 0
        except Exception as e:
            log.debug("DevTools 预热批次跳过: %s", e)
            break
    return ok


def _dt_prewarm(port: int, cid: str, ip: str) -> None:
    """后台预热整棵依赖树：实例打开同屏页时触发，不阻塞页面返回。"""
    try:
        n = _dt_discover(port, cid, ip, bare=True)
        log.info("DevTools 静态资源预热完成: 端口=%s 模块数=%d", port, n)
    except Exception as e:
        log.debug("DevTools 预热跳过: %s", e)




# 进程启动：从上次落盘的 dt_cache.json 恢复事件 / body 缓存（重启后重连
# DevTools 列表不再为空）；进程退出（含 SIGTERM 后的正常清理路径）强制落盘。
# 单独 import 本模块（没有 main，如单测 / 工具脚本）时拿不到 DATA_DIR，
# 恢复与落盘都静默跳过，避免在 atexit 时刷一行伪失败日志。
if _sys.modules.get("app.main") or _sys.modules.get("main"):
    _dt_persist_restore()
    atexit.register(_dt_persist_flush_now)
