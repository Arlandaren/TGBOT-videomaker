// Actual Mini App entrypoint with synthetic boot data and an intercepted fake
// provider; every browser request is fulfilled or aborted locally.
const {chromium}=require("playwright"),fs=require("fs"),path=require("path"),assert=require("node:assert/strict");
const root=path.join(__dirname,"../src/webapp/static");
const boot=JSON.parse(fs.readFileSync(process.env.CLIPLY_CONVERSION_BOOT,"utf8"));
const id="11111111-1111-4111-8111-111111111111", link="https://payment.wata.pro/pay-form/mock";
let owner=42,created=0,invoice=0,uploads=0,finishes=0,mode="live",conflict=false,opened=[];
function status() {
 const now=new Date(),expires=new Date(+now+(mode==="live"?3600000:-1000));
 return {tokens:23,server_now:now.toISOString(),expires_at:expires.toISOString(),
   status:mode==="paid"?"paid":mode==="final"?"expired":"pending",
   final:mode==="paid"||mode==="final",credited:mode==="paid",link_open:mode==="live"};
}
(async()=>{
 const browser=await chromium.launch({headless:true,args:["--no-sandbox"]});
 try {
  const context=await browser.newContext({viewport:{width:390,height:844},locale:"ru-RU"});
  const page=await context.newPage(),errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.exposeFunction("fixtureOpen",u=>{opened.push(u)});
  await page.addInitScript(()=>{
    const no=()=>{};
    window.Telegram={WebApp:{initData:"synthetic",initDataUnsafe:{user:{language_code:"ru"}},
      ready:no,expand:no,disableVerticalSwipes:no,enableClosingConfirmation:no,disableClosingConfirmation:no,
      setHeaderColor:no,setBackgroundColor:no,setBottomBarColor:no,onEvent:no,BackButton:{onClick:no,show:no,hide:no},
      HapticFeedback:{impactOccurred:no,notificationOccurred:no,selectionChanged:no},colorScheme:"light",
      isVersionAtLeast:()=>true,openLink:u=>window.fixtureOpen(u),openInvoice:()=>{throw Error("Unexpected invoice UI")},showPopup:data=>{window.__lastPopup=data}}};
  });
  await page.route("**/*",async r=>{
    const u=new URL(r.request().url()),p=u.pathname,m=r.request().method();
    if(u.origin!=="https://fixture.invalid")return r.abort();
    const json=(body,status=200)=>r.fulfill({status,contentType:"application/json",body:JSON.stringify(body)});
    if(p==="/")return r.fulfill({path:path.join(root,"index.html"),contentType:"text/html"});
    if(p.startsWith("/static/")){
      const f=path.resolve(root,p.slice(8)); if(!f.startsWith(root+path.sep)||!fs.existsSync(f)||!fs.statSync(f).isFile())return r.fulfill({status:404,body:""});
      const contentType=f.endsWith(".js")?"text/javascript":f.endsWith(".css")?"text/css":f.endsWith(".svg")?"image/svg+xml":undefined;
      return r.fulfill({path:f,...(contentType?{contentType}:{})});
    }
    if(p==="/api/bootstrap")return json({...boot,user:{...boot.user,id:owner,balance:23,videos_done:0,lang:"ru",clean_export_unlocked:mode==="paid"&&owner===42}});
    if(p==="/api/jobs")return json({jobs:[],balance:23,clean_export_unlocked:mode==="paid"&&owner===42});
    if(p==="/api/wata/orders"&&m==="POST"){
      created++;
      if(conflict)return json({error:"Уже открыта оплата",code:"pay.starter_pending"},409);
      return json({order_id:id,url:link,tokens:23,...status()});
    }
    if(p==="/api/wata/orders/"+id)return owner===42?json(status()):json({error:"Not found"},404);
    if(p==="/api/invoice"){invoice++;return json({code:"pay.starter_pending",error:"Уже открыта оплата"},409);}
    if(p==="/api/uploads"&&m==="POST"){uploads++;return json({upload_id:"synthetic-upload",chunk_bytes:1048576,received:r.request().postDataJSON().size});}
    if(p==="/api/uploads/synthetic-upload/finish"&&m==="POST"){finishes++;return json({job:{id:"stub",status:"queued",progress:0}});}
    if(p.startsWith("/api/"))return json({});
    return r.fulfill({status:404,body:""});
  });
  await page.goto("https://fixture.invalid/?screen=edit");
  await page.locator('[data-screen="edit"]:not([hidden]) #dropzone').waitFor();
  assert.match(await page.locator("#trial-upload-notice").textContent(),/бесплатно.*водяным знаком/);
  const firstView = await page.locator("#dropzone").boundingBox();
  assert(firstView && firstView.y>=0 && firstView.y+firstView.height<760, JSON.stringify(firstView));
  assert.equal(await page.locator('[data-i18n="edit.speech_hint"]').count(),0);
  assert.equal(await page.locator("#long-video-hint").count(),0);
  await page.locator("#requirements").click();
  const requirements = await page.evaluate(()=>window.__lastPopup);
  assert.match(requirements.message,/разборчивой речи/);
  if(boot.limits.long_video_seconds && boot.limits.max_minutes*60>boot.limits.long_video_seconds) assert.match(requirements.message,/1080p.*30/);
  if(process.env.CLIPLY_ONBOARDING_SCREENSHOT) await page.screenshot({path:process.env.CLIPLY_ONBOARDING_SCREENSHOT});
  await page.locator("#file-input").setInputFiles(process.env.CLIPLY_CONVERSION_VIDEO);
  await page.locator("#next:not(.is-idle)").waitFor();
  await page.locator("#next").click();
  await page.locator('[data-step="2"]:not([hidden])').waitFor();
  await page.locator("#cta").click();
  await page.waitForFunction(()=>!document.querySelector('[data-step="1"]').hidden);
  assert.equal(uploads,1);assert.equal(finishes,1);
  await page.goto("https://fixture.invalid/?screen=balance");
  await page.locator("#pay:visible").waitFor();
  await page.locator("#pay").click();
  await page.waitForFunction(()=>!document.querySelector("#wata-resume-button").hidden);
  await page.waitForFunction(()=>document.querySelector("#pay").hidden);
  assert.equal(created,1);
  await page.locator("#wata-resume-button").click();
  await page.waitForTimeout(100);
  assert.deepEqual(opened,[link,link]);assert.equal(created,1);assert.equal(invoice,0);
  // Switching payment-method radio in the same checkout cannot produce an invoice.
  await page.locator("#pay-methods button").last().click();
  assert.equal(await page.locator("#pay").isHidden(),true);
  assert.equal(invoice,0);
  await page.reload();
  await page.locator("#wata-resume:visible").waitFor();
  await page.waitForFunction(()=>document.querySelector("#wata-resume-status").textContent.includes("ранее открытое"));
  assert.equal(await page.locator("#wata-resume-button").isHidden(),true);
  assert.equal(await page.locator("#pay").isHidden(),true);
  const keys=await page.evaluate(()=>Object.entries(sessionStorage));
  assert(keys.some(([k,v])=>k==="cliply-wata-order:42"&&v.includes("11111111")));
  assert(!JSON.stringify(keys).includes("payment.wata.pro"));
  mode="expired";await page.evaluate(()=>document.dispatchEvent(new Event("visibilitychange")));
  await page.waitForFunction(()=>document.querySelector("#wata-resume-status").textContent.includes("истекла"));
  assert.equal(await page.locator("#wata-resume-button").isHidden(),true);
  mode="final";await page.evaluate(()=>document.dispatchEvent(new Event("visibilitychange")));
  await page.locator("#pay:visible").waitFor();
  assert.equal(created,1);assert.equal(invoice,0);
  // Owner switch does not surface another owner's remembered state, and an
  // unknown live server checkout remains server-blocked without a fake link.
  await page.evaluate(()=>sessionStorage.setItem("cliply-wata-order:42","11111111-1111-4111-8111-111111111111"));
  owner=43;mode="live";conflict=true;await page.reload();
  await page.locator("#pay:visible").waitFor();
  assert.equal(await page.locator("#wata-resume").isHidden(),true);
  await page.locator("#pay").click(); await page.waitForTimeout(150);
  assert.equal(created,2); assert.equal(opened.length,2); assert.equal(invoice,0);
  assert.deepEqual(errors,[]);
  console.log("PASS: fresh file upload entry, same-order resume, owner reload, expiry/final, owner switch and server conflict; no real network");
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
