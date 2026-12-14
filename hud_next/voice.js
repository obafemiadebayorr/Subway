/* Voice notes: a visualizer and a recorder, shared by the composer and the multiplayer thread.
   The visualizer is a plain-JS port of 21st.dev themeocean/interactive-ai-voice-assistant-audio-visualizer
   (framer-motion springs become CSS transitions and keyframes). Two changes for old laptops:
   nothing animates while idle, and the glow is a gradient instead of a blur filter.
   window.SubwayVoice = { visualizer(opts), recorder(opts), supported() } */
(function(){
"use strict";
const SIZES={sm:{u:3,h:6},md:{u:6,h:12},lg:{u:8,h:12}};
const LABEL={idle:"Voice note: ready",listening:"Recording a voice note",thinking:"Preparing the voice note",speaking:"Playing the voice note"};
const reducedQ=window.matchMedia?matchMedia("(prefers-reduced-motion: reduce)"):{matches:false};

function visualizer({size="sm",bars=7,label}={}){
  const S=SIZES[size]||SIZES.sm,u=S.u,count=Math.max(5,Math.min(15,Math.round(bars))),mid=(count-1)/2,centre=Math.floor(mid);
  const gap=u*2.2,maxH=u*S.h,radius=u*3.4,dot=u*0.9,boxW=count*gap+u*2,boxH=maxH+u*2;
  const root=document.createElement("div");root.className="sv-viz";root.setAttribute("role","img");
  root.style.width=boxW+"px";root.style.height=boxH+"px";
  const glow=document.createElement("div");glow.className="sv-glow";glow.setAttribute("aria-hidden","true");
  glow.style.width=glow.style.height=(boxH*1.6)+"px";
  const group=document.createElement("div");group.className="sv-group";group.setAttribute("aria-hidden","true");
  const outers=[],inners=[];
  for(let i=0;i<count;i++){const o=document.createElement("span");o.className="sv-bar";const n=document.createElement("span");n.className="sv-in";
    n.style.setProperty("--i",i);n.style.setProperty("--lo",(0.4+0.08*(i%3)).toFixed(2));n.style.setProperty("--dur",(0.9+(i%4)*0.13).toFixed(2)+"s");
    o.append(n);group.append(o);outers.push(o);inners.push(n);}
  root.append(glow,group);
  let state="idle",levels=Array(count).fill(0.2),amp=0.5,ext=null,sim=0;
  const env=i=>1-(Math.abs(i-mid)/(mid+1))*0.65;
  function place(){const reduced=reducedQ.matches;
    outers.forEach((o,i)=>{let w,hh,x=0,y=0,op=1;const e=env(i),ang=(i/count)*Math.PI*2-Math.PI/2;
      if(state==="idle"){if(i===centre){w=hh=u*1.6;}else{w=hh=u*0.6;op=0;}}
      else if(state==="listening"){w=u;hh=Math.max(u,(reduced?e*0.5:levels[i])*maxH);x=(i-mid)*gap;}
      else if(state==="thinking"){w=hh=dot;x=Math.cos(ang)*radius;y=Math.sin(ang)*radius;}
      else{w=u;hh=Math.max(u*1.2,maxH*(0.35+0.65*e)*(reduced?0.8:1));x=(i-mid)*gap;}
      o.style.width=w+"px";o.style.height=hh+"px";o.style.opacity=op;o.style.transform=`translate(${x.toFixed(1)}px,${y.toFixed(1)}px)`;});}
  // Speech-like levels, centre bars loudest. Driven by a real mic level when one is given.
  function step(){amp=Math.min(1,Math.max(0.15,amp+(Math.random()-0.5)*0.5));const loud=ext==null?amp:ext;
    levels=levels.map((p,i)=>p*0.35+Math.min(1,env(i)*(0.2+loud*0.8*(0.5+Math.random()*0.5)))*0.65);place();}
  function setState(s){if(!LABEL[s])s="idle";state=s;root.dataset.state=s;root.setAttribute("aria-label",label||LABEL[s]);
    clearInterval(sim);sim=0;if(s==="listening"&&!reducedQ.matches)sim=setInterval(step,90);
    if(s!=="listening")levels=Array(count).fill(0.2);place();}
  setState("idle");
  return{el:root,setState,get state(){return state;},setLevel(v){ext=v==null?null:Math.max(0,Math.min(1,+v||0));},destroy(){clearInterval(sim);}};
}

function supported(){return!!(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia&&window.MediaRecorder);}
const MIMES=["audio/webm;codecs=opus","audio/webm","audio/mp4","audio/ogg;codecs=opus"];
const EXT=m=>/mp4|aac/.test(m)?"m4a":/ogg/.test(m)?"ogg":"webm";

/* recorder({onLevel, maxMs}) -> {start(), stop() -> Promise<{blob,file,url,durationMs,mime}>, cancel(), get recording, get elapsedMs}
   onLevel(0..1) fires every 90ms while recording only. */
function recorder({onLevel,maxMs=5*60*1000,onAutoStop}={}){
  let stream=null,rec=null,chunks=[],ctx=null,meter=0,t0=0,cap=0,mime="";
  function cleanup(){clearInterval(meter);meter=0;clearTimeout(cap);cap=0;
    if(stream)stream.getTracks().forEach(t=>t.stop());stream=null;if(ctx)ctx.close().catch(()=>{});ctx=null;}
  async function start(){
    if(!supported())throw new Error("This browser can't record audio");
    if(rec)return;
    stream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true}});
    mime=MIMES.find(t=>MediaRecorder.isTypeSupported&&MediaRecorder.isTypeSupported(t))||"";
    rec=new MediaRecorder(stream,mime?{mimeType:mime}:undefined);mime=rec.mimeType||mime||"audio/webm";chunks=[];
    rec.ondataavailable=e=>{if(e.data&&e.data.size)chunks.push(e.data);};
    rec.start(250);t0=performance.now();
    try{const AC=window.AudioContext||window.webkitAudioContext;ctx=new AC();const an=ctx.createAnalyser();an.fftSize=512;
      ctx.createMediaStreamSource(stream).connect(an);const buf=new Uint8Array(an.fftSize);
      meter=setInterval(()=>{an.getByteTimeDomainData(buf);let sum=0;for(const v of buf){const d=(v-128)/128;sum+=d*d;}
        if(onLevel)onLevel(Math.min(1,Math.sqrt(sum/buf.length)*4));},90);}catch(_){/* no meter: the visualizer simulates */}
    cap=setTimeout(()=>{if(onAutoStop)onAutoStop();},maxMs);
  }
  function stop(){
    if(!rec)return Promise.reject(new Error("Not recording"));
    const r=rec;rec=null;const durationMs=Math.round(performance.now()-t0);
    return new Promise(res=>{r.onstop=()=>{cleanup();const blob=new Blob(chunks,{type:mime});chunks=[];
      const d=new Date(),p=n=>String(n).padStart(2,"0");
      const name=`voice-note-${d.getFullYear()}${p(d.getMonth()+1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}.${EXT(mime)}`;
      const file=new File([blob],name,{type:mime.split(";")[0]});
      res({blob,file,url:URL.createObjectURL(blob),durationMs,mime});};
      try{r.stop();}catch(_){r.onstop();}});
  }
  function cancel(){if(rec){const r=rec;rec=null;r.onstop=null;try{r.stop();}catch(_){}}chunks=[];cleanup();}
  return{start,stop,cancel,get recording(){return!!rec;},get elapsedMs(){return rec?performance.now()-t0:0;}};
}

function fmt(ms){const s=Math.max(0,Math.round((ms||0)/1000));return`${Math.floor(s/60)}:${String(s%60).padStart(2,"0")}`;}

window.SubwayVoice={visualizer,recorder,supported,fmt};
})();
