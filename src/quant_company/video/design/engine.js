let CH=[];
const $=(s,r=document)=>r.querySelector(s), $$=(s,r=document)=>[...r.querySelectorAll(s)];
const clamp=(x,a=0,b=1)=>Math.max(a,Math.min(b,x));
const prog=(lt,s,d)=>clamp((lt-s)/d);
const NS='http://www.w3.org/2000/svg';
const el=(tag,attrs={},html='')=>{const e=document.createElementNS(NS,tag);for(const k in attrs)e.setAttribute(k,attrs[k]);if(html)e.innerHTML=html;return e;};

/* ---------- motion language (spec §5, template v6 of 2026-12-07): one main movement per scene, then the frame holds
   still. Lines rise out of their own baseline (14 frames), cards and pictures rise 36px as they fade in (18 frames),
   lines and bars draw (36 / 18 frames), the camera moves sideways between scenes (22 frames) and a photo eases 4%
   closer over its scene. No tilt, count-ups, pops or particles. Start times sit on a 6-frame grid. ---------- */
const FPS=30;
function bez(x1,y1,x2,y2){const cx=3*x1,bx=3*(x2-x1)-cx,ax=1-cx-bx,cy=3*y1,by=3*(y2-y1)-cy,ay=1-cy-by;
 const X=t=>((ax*t+bx)*t+cx)*t,Y=t=>((ay*t+by)*t+cy)*t,dX=t=>(3*ax*t+2*bx)*t+cx;
 return x=>{if(x<=0)return 0;if(x>=1)return 1;let t=x;for(let i=0;i<8;i++){const d=dX(t);if(Math.abs(d)<1e-6)break;t-=(X(t)-x)/d;}return Y(clamp(t));};}
const REV=bez(0.16,1,0.3,1), CAM=bez(0.65,0,0.35,1), DRAW=bez(0.33,0,0.25,1);
const REVEAL=14/FPS, PANEL=18/FPS, MOVE=22/FPS, BAR=18/FPS, TAB=12/FPS, HL=12/FPS, ZOOM=0.04;
// The camera leaves a scene 0.1 s before its end; the next scene's own motion waits until the camera has landed.
const LEAVE=0.1, SETTLE=MOVE-LEAVE-0.2;
const grid=s=>Math.round(s*FPS/6)*6/FPS;

/* ---------- fit: [data-fit] text shrinks until it fits its box (2026-10-13 PM: '배럴당 1~2달러', '19.6%' ran off screen).
   Measured once, at the first seek (the renderer awaits document.fonts.ready first). */
let fitted=false;
function fitText(){
 for(const scn of $$('.scene')){const shown=scn.style.display;scn.style.display='block';
  for(const e of $$('[data-fit]',scn)){
   let size=parseFloat(getComputedStyle(e).fontSize);const floor=size*0.45;
   while(e.scrollWidth>e.clientWidth+1&&size>floor){size*=0.94;e.style.fontSize=size.toFixed(1)+'px';}}
  // Values shown side by side share the smallest fitted size (10/14 PM: each counter value shrank on its own, so the
  // shortest number, '4000명', was drawn the largest beside '28만3000명' and read as the biggest change).
  const groups={};
  for(const e of $$('[data-fit-group]',scn))(groups[e.dataset.fitGroup]??=[]).push(e);
  for(const g of Object.values(groups)){const min=Math.min(...g.map(e=>parseFloat(getComputedStyle(e).fontSize)));
   g.forEach(e=>{e.style.fontSize=min.toFixed(1)+'px';});}
  // Text in a fixed-height row or card shrinks until it stays inside it (11/05 PM, 11/06 AM: a signals row's reading ran
  // to four lines, out of its row and into the next).
  for(const row of $$('.sig',scn)) for(const e of $$('.sthen,.sconds',row)){
   let size=parseFloat(getComputedStyle(e).fontSize);const floor=size*0.78;
   while(e.offsetHeight>row.clientHeight-12&&size>floor){size*=0.95;e.style.fontSize=size.toFixed(1)+'px';}}
  // A [data-fitbox] region scales its content down until it fits the region's height (10/14 AM: the map panel's text ran
  // over its cost box and down to the captions).
  for(const box of $$('[data-fitbox]',scn)){const inner=box.firstElementChild;let z=1;
   while(inner&&box.scrollHeight>box.clientHeight+1&&z>0.62){z-=0.04;inner.style.zoom=z.toFixed(2);}}
  scn.style.display=shown;}
 measureTabs();
}

/* ---------- boot: fixed frame + scenes from EP. The plan's ticker stays in the plan and is no longer drawn: a crawl
   under the captions was the busiest thing on screen (owner, 2026-12-07). ---------- */
// What the yellow tab says for each chapter.
const TAB_NAMES={'':'오늘의 질문','요약':'세 가지 요약','시장':'시장 한눈에','핵심 이슈':'핵심 이슈','함께 볼 이슈':'함께 볼 이슈','일정':'일정과 확인할 신호'};
const tabName=c=>TAB_NAMES[c]??c;
function boot(){
 // Load every weight now so document.fonts.ready (awaited before the first seek) covers text in hidden scenes too.
 for(const w of [500,600,700,800]) document.fonts.load(`${w} 40px Pretendard`);
 for(const w of [600,700,800]) document.fonts.load(`${w} 40px BarlowC`);
 $('#brand').textContent=EP.brand_name||'뭐든story'; if(EP.logo) $('#logo').src=EP.logo;
 $('#bl').textContent=EP.brand_label||''; $('#dd').textContent=EP.date_label||''; $('#ds').textContent=EP.sample_mark||'';
 CH=EP.chapter_names;
 const stage=$('#stage');
 for(const sc of EP.scenes){const d=document.createElement('div');d.className=sc.brand?'scene full':'scene';d.dataset.t0=sc.t0;d.dataset.t1=sc.t1;d.dataset.ch=sc.chapter;d.dataset.id=sc.id;d.dataset.type=sc.type;
  d.innerHTML=CARDS[sc.type](sc.data,sc);stage.appendChild(d);}
 for(const f of POST) f();
 tidyText(stage);
}

/* ---------- line breaks: a ' · ' separator stays at the end of its line, never starts the next one (11/06 AM: '· 8월 이후
   두 번째 하향' opened a line). Counted values ([data-count]) keep their text. ---------- */
function tidyText(root){
 const w=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);const nodes=[];let n;
 while((n=w.nextNode())) if(n.textContent.includes('·')&&!n.parentElement.closest('[data-count],svg')) nodes.push(n);
 for(const t of nodes) t.textContent=t.textContent.replace(/[ \u00a0]+·[ \u00a0]+/g,'\u00a0· ').replace(/(\S)·/g,'$1\u2060·');
}

// The tab's width for each chapter name, measured once the fonts are in.
const TABW={};
function measureTabs(){const s=$('#tab0');for(const c of ['',...CH]){s.textContent=tabName(c);TABW[c]=s.offsetWidth;}s.textContent='';}

// A line of text rises out of its own baseline: it starts one line-height low, clipped at its final bottom edge, so
// the top of the letters shows first. Cards and pictures (taller than 160px) rise 36px as they fade in, flat: the
// v5 backward tilt read as an effect (owner, 2026-12-07).
const big=e=>(e.__h??(e.__h=e.offsetHeight))>160;
function revealHTML(e,k){
 if(k>=1){if(e.__r){e.style.clipPath='';e.style.transform='';e.style.opacity='';e.__r=0;}return;}
 e.__r=1;
 if(big(e)){e.style.opacity=k.toFixed(3);e.style.transform=`translateY(${(36*(1-k)).toFixed(1)}px)`;return;}
 const p=((1-k)*100).toFixed(2);
 e.style.opacity=k>0?1:0; e.style.transform=`translateY(${p}%)`; e.style.clipPath=`inset(-12px -80px ${p}% -80px)`;
}
function revealSVG(e,k){e.style.opacity=k.toFixed(3);e.setAttribute('transform',`translate(0,${((1-k)*10).toFixed(2)})`);}

function animate(scn,lt){
 for(const e of $$('[data-in],[data-pop]',scn)){const s=grid(+(e.dataset.in||e.dataset.pop).split(',')[0]);
  if(e instanceof SVGElement) revealSVG(e,REV(prog(lt,s,10/FPS))); else revealHTML(e,REV(prog(lt,s,big(e)?PANEL:REVEAL)));}
 for(const e of $$('[data-count]',scn)) if(e.textContent!==e.dataset.target) e.textContent=e.dataset.target;
 for(const e of $$('[data-bar]',scn)){const s=grid(+e.dataset.bar.split(',')[0]);e.style.transform=`scaleX(${DRAW(prog(lt,s,BAR))})`;}
 for(const e of $$('[data-vbar]',scn)){const s=grid(+e.dataset.vbar.split(',')[0]);const p=DRAW(prog(lt,s,BAR));
  if(!e.dataset.y){e.dataset.y=e.getAttribute('y');e.dataset.h=e.getAttribute('height');}const H=+e.dataset.h*p;e.setAttribute('height',H);e.setAttribute('y',+e.dataset.y+(+e.dataset.h-H));}
 for(const e of $$('[data-draw]',scn)){const [s0,d=1.2]=e.dataset.draw.split(',').map(Number);const L=e.__L||(e.__L=e.getTotalLength()+1);const p=DRAW(prog(lt,grid(s0),d));e.style.strokeDasharray=`${L} ${L}`;e.style.strokeDashoffset=L*(1-p);e.style.opacity=p>0?1:0;}
 for(const e of $$('[data-follow]',scn)){const [sel,s,d]=e.dataset.follow.split(',');const path=$(sel,scn);const L=path.__L||(path.__L=path.getTotalLength());const p=DRAW(prog(lt,grid(+s),+d));const q=path.getPointAtLength(Math.min(L-1,L*p));e.setAttribute('transform',`translate(${q.x},${q.y})`);e.style.opacity=p>0?1:0;}
 for(const e of $$('[data-hl]',scn)){const k=DRAW(prog(lt,grid(+e.dataset.hl),HL));e.style.backgroundSize=`${(k*100).toFixed(1)}% 22%`;}
 // A photo eases closer across its whole scene, 4% at most.
 const len=Math.max(1,(+scn.dataset.t1)-(+scn.dataset.t0));
 for(const e of $$('[data-kb]',scn)) e.style.transform=`scale(${(1+ZOOM*clamp(lt/len)).toFixed(4)})`;
}

function tabs(t,curCh){
 const tab=$('#tab'), a=$('#tab0'), b=$('#tab1'); if(!tab) return;
 // The chapter shown TAB seconds ago: its name rises out of the tab while the new one rises in, and the tab follows
 // the new name's width.
 const at=x=>{let c='';for(const scn of $$('.scene')){if(x>=+scn.dataset.t0&&x<+scn.dataset.t1){c=scn.dataset.ch;break;}}return c;};
 let from=curCh,k=1;
 for(let f=1;f<=12;f++){const c=at(t-f/FPS);if(c!==curCh){from=c;k=REV((f-1)/12);break;}}
 if(b.dataset.c!==curCh){b.textContent=tabName(curCh);b.dataset.c=curCh;}
 if(a.dataset.c!==from){a.textContent=tabName(from);a.dataset.c=from;}
 const w0=TABW[from]??0, w1=TABW[curCh]??0;
 tab.style.width=(96+44+w0+(w1-w0)*k).toFixed(1)+'px';
 a.style.transform=`translateY(${(-k*100).toFixed(1)}%)`; a.style.opacity=from===curCh?0:1;
 b.style.transform=k<1?`translateY(${((1-k)*100).toFixed(1)}%)`:'';
}

// Balanced caption lines are shorter than the box; the box shrinks to its widest line.
function hug(box){box.style.width='';const rg=document.createRange();rg.selectNodeContents(box);let l=Infinity,r=-Infinity;
 for(const q of rg.getClientRects()){if(q.width<1)continue;l=Math.min(l,q.left);r=Math.max(r,q.right);}
 if(r>l) box.style.width=Math.ceil(r-l+2)+'px';}

function seek(t){
 if(!fitted){fitted=true;fitText();}
 const scenes=$$('.scene'), last=scenes.length-1;
 let cur=null, top=1;
 scenes.forEach((scn,i)=>{
  const t0=+scn.dataset.t0,t1=+scn.dataset.t1;
  const start=i===0?t0:t0-LEAVE, end=i===last?t1:t1-LEAVE+MOVE;
  const vis=t>=start&&t<end; scn.style.display=vis?'block':'none';
  if(t>=t0&&t<t1) cur=scn;
  if(!vis) return;
  const kin=i===0?1:CAM(prog(t,t0-LEAVE,MOVE)), kout=i===last?0:CAM(prog(t,t1-LEAVE,MOVE));
  scn.style.transform=(kin<1||kout>0)?`translateX(${((1-kin)*1920-kout*1920).toFixed(1)}px)`:'';
  // The top bar belongs to the briefing: it fades out while the camera moves onto the fixed opening or closing.
  if(scn.classList.contains('full')) top=Math.min(top,1-kin+kout);
  const lt=t-t0-(i===0?0:SETTLE);
  if(SEEK[scn.dataset.type]) SEEK[scn.dataset.type](scn,lt);
  animate(scn,lt);
 });
 if(!cur) cur=scenes[t<0?0:last];
 top=clamp(top); $('#top').style.opacity=top.toFixed(3); document.body.classList.toggle('full',top===0);
 tabs(t,cur?cur.dataset.ch:'');
 // captions rise out of their band
 const cb=$('#capbox'); const c=EP.captions.find(c=>t>=c[0]&&t<c[1]);
 if(c){if(cb.dataset.k!==String(c[0])){cb.style.transform='';cb.innerHTML=c[2];cb.dataset.k=String(c[0]);hug(cb);}const k=REV(prog(t,c[0],REVEAL));
  cb.style.opacity=1;cb.style.transform=k<1?`translateY(${((1-k)*100).toFixed(1)}%)`:'';}
 else {cb.style.opacity=0;cb.style.transform='';}
}
window.seek=seek;
