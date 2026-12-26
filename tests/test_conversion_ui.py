"""Deterministic UI state tests for the real Mini App WATA code (no provider)."""
from pathlib import Path
import subprocess

APP = (Path(__file__).resolve().parents[1] / "src/webapp/static/app.js").read_text()
HTML = (Path(__file__).resolve().parents[1] / "src/webapp/static/index.html").read_text()


def test_wata_same_order_resume_and_reload_does_not_persist_url():
    part = APP[APP.index("let wataPending = null;"):APP.index("\nasync function buy(tokens)")]
    script = """
const assert = require('node:assert/strict');
const state = {boot:{user:{id:42}},screen:'tariffs'};
const dom = {};
const $ = k => dom[k] ??= {};
const tr = k => k;
const cache = new Map();
const sessionStorage = {getItem:k=>cache.get(k),setItem:(k,v)=>cache.set(k,v),removeItem:k=>cache.delete(k)};
const document = {addEventListener(){},removeEventListener(){}};
const timer = fn => 1;
const setTimeout=timer,clearTimeout=()=>{};
let opened=[],posts=0,mode='live',refreshes=0;
const tg={openLink:u=>opened.push(u)};
const haptic=()=>{},toast=()=>{},hideToast=()=>{},popup=()=>{},tokensWord=()=>'tokens',refreshBoot=async()=>{refreshes++},renderTariffs=()=>renderWataResume();
const id='11111111-1111-4111-8111-111111111111',link='https://payment.wata.pro/pay-form/mock';
const api=async (route,options={})=>{
 if(options.method==='POST'){posts++;return {order_id:id,url:link,tokens:23};}
 if(state.boot.user.id!==42)throw Object.assign(Error('not found'),{status:404});
 return {tokens:23,server_now:new Date().toISOString(),expires_at:new Date(Date.now()+(mode==='live'?60000:-1000)).toISOString(),status:mode==='paid'?'paid':'pending',final:mode==='paid',credited:mode==='paid',link_open:mode==='live'};
};
"""
    script += part + """
;(async()=>{
 assert.equal(wataUrl('http://payment.wata.pro/pay-form/foo'),null);
 assert.equal(wataUrl('javascript:alert(1)'),null);
 assert.equal(wataUrl('https://user@payment.wata.pro/pay-form/foo'),null);
 assert.equal(wataUrl('https://secure.example.invalid/new/checkout?token=x'),'https://secure.example.invalid/new/checkout?token=x');
 await buyWata(23); assert.equal(posts,1);assert.deepEqual(opened,[link]);
 await resumeWata(activeWata());assert.deepEqual(opened,[link,link]);
 await buyWata(23);assert.equal(posts,1);
 assert.equal(cache.get('cliply-wata-order:42'),id);
 assert(!JSON.stringify([...cache]).includes(link));
 wataPending=null;restoreWata();assert.equal(activeWata().url,null);
 await checkWata(activeWata());assert.equal($('#wata-resume-button').hidden,true);
 await resumeWata(activeWata());assert.equal(opened.length,2);
 mode='expired';await checkWata(activeWata());assert.equal(activeWata().linkOpen,false);
 assert.equal($('#wata-resume-status').textContent,'pay.resume_expired');
 state.boot.user.id=43;assert.equal(activeWata(),null);restoreWata();assert.equal(activeWata(),null);
 state.boot.user.id=42;restoreWata();mode='paid';
 await buyWata(23);assert.equal(posts,1);assert.equal(activeWata(),null);
 assert.equal(cache.has('cliply-wata-order:42'),false);assert.equal(refreshes,1);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run(["node", "-e", script], capture_output=True, check=True, text=True)


def test_direct_edit_and_resume_markup_contract():
    assert 'data-screen="edit"' in HTML and 'id="file-input"' in HTML
    assert 'id="wata-resume"' in HTML and 'id="wata-resume-button"' in HTML
    assert 'restoreWata();\n  go(query.get("screen")' in APP


def test_upload_first_screen_keeps_technical_details_in_requirements():
    step = HTML[HTML.index('data-step="1"'):HTML.index('id="layout-seg"')]
    assert 'data-i18n="edit.s1_title"' in step
    assert 'data-i18n="edit.speech_hint"' not in step
    assert 'long-video-hint' not in HTML and 'long-video-hint' not in APP
    assert HTML.index('id="dropzone"') < HTML.index('id="trial-upload-notice"')
    requirements = APP[APP.index('$("#requirements").addEventListener'):APP.index('$("#via-chat").addEventListener')]
    for key in ("req.duration", "req.size", "req.long_video", "edit.speech_hint", "req.orientation"):
        assert key in requirements
    assert 'notice.textContent = tr("trial.preupload")' in APP
