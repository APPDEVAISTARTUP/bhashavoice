(function(){
var nav=document.querySelector("#nav"), content=document.querySelector(".content");
if(!nav||!content||window.__bvCreatorToolsLoaded)return;window.__bvCreatorToolsLoaded=true;
var tools=[
{id:"podcast-studio",title:"Podcast Studio",sub:"Speaker-aware podcast transcription and exports.",icon:"🎙",mode:"podcast"},
{id:"auto-subtitles",title:"Auto Subtitle Generator",sub:"Create timed subtitles and export SRT or VTT.",icon:"▤",mode:"subtitle"},
{id:"podcast-repurposer",title:"Podcast Repurposer",sub:"Turn long-form audio into ready-to-publish content.",icon:"✦",mode:"repurpose"}];
function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,function(c){return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]})}
var group=document.createElement("div");group.className="bv-creator-group";group.style.cssText="display:flex;flex-direction:column;gap:3px";
var toggle=document.createElement("button");toggle.type="button";toggle.innerHTML="<span>✦</span><span style='flex:1;text-align:left'>Creator Tools</span><span class='bv-creator-chevron'>⌄</span>";
toggle.style.cssText="all:unset;cursor:pointer;display:flex;align-items:center;gap:12px;padding:10px 12px;border-radius:12px;font-weight:700;font-size:14.5px;color:var(--ink-2)";
var submenu=document.createElement("div");submenu.style.cssText="display:none;flex-direction:column;gap:2px;padding:3px 0 5px 16px";
toggle.addEventListener("click",function(){var opened=submenu.style.display!=="none";submenu.style.display=opened?"none":"flex";toggle.querySelector(".bv-creator-chevron").textContent=opened?"⌄":"⌃"});
group.appendChild(toggle);group.appendChild(submenu);var interpreter=nav.querySelector('button[data-go="interpreter"]');if(interpreter&&interpreter.nextSibling)nav.insertBefore(group,interpreter.nextSibling);else nav.appendChild(group);
tools.forEach(function(t){
var b=document.createElement("button");b.type="button";b.innerHTML="<span>"+t.icon+"</span><span>"+t.title+"</span>";
b.style.cssText="all:unset;cursor:pointer;display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:10px;font-weight:600;font-size:13.5px;color:var(--ink-2)";
submenu.appendChild(b);b.addEventListener("click",function(e){e.preventDefault();e.stopPropagation();open(t.id)});
var s=document.createElement("section");s.className="view";s.id="view-"+t.id;
s.innerHTML="<div class='page-head'><div><h1>"+t.title+"</h1><p>"+t.sub+"</p></div></div><div class='card' style='padding:22px;margin-bottom:16px'><h3>Upload media</h3><p class='note'>Audio or MP4 · up to the existing platform upload limit.</p><label class='btn btn-ghost' for='"+t.id+"-file'>Choose file</label><input id='"+t.id+"-file' type='file' accept='audio/*,video/mp4,.mp4' style='display:none'><span id='"+t.id+"-label' class='note' style='margin-left:10px'>No file selected</span><div class='field'><label class='lbl'>Language</label><select class='ctl' id='"+t.id+"-lang'><option value='unknown'>Auto-detect</option><option value='hi-IN'>Hindi</option><option value='en-IN'>English</option><option value='bn-IN'>Bengali</option><option value='ta-IN'>Tamil</option><option value='te-IN'>Telugu</option><option value='mr-IN'>Marathi</option><option value='gu-IN'>Gujarati</option><option value='kn-IN'>Kannada</option><option value='ml-IN'>Malayalam</option><option value='pa-IN'>Punjabi</option><option value='od-IN'>Odia</option></select></div><div class='field'><button class='btn btn-brand' id='"+t.id+"-run'>"+(t.mode==="repurpose"?"Repurpose podcast":"Process media")+"</button><span class='note' id='"+t.id+"-status' style='margin-left:12px'></span></div></div><div class='card' id='"+t.id+"-result' style='padding:22px' hidden></div>";
content.appendChild(s);
});
function open(id){document.querySelectorAll(".view").forEach(function(v){v.classList.toggle("active",v.id==="view-"+id)});var t=tools.find(function(x){return x.id===id});var h=document.querySelector("#tool-title"),p=document.querySelector("#tool-sub");if(h)h.textContent=t.title;if(p)p.textContent=t.sub;document.querySelectorAll("#nav button").forEach(function(b){b.classList.toggle("active",b.textContent.indexOf(t.title)>=0)});window.scrollTo({top:0,behavior:"smooth"})}
function stamp(sec){sec=Math.max(0,Number(sec)||0);var h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),s=Math.floor(sec%60),ms=Math.floor(sec%1*1000);return String(h).padStart(2,"0")+":"+String(m).padStart(2,"0")+":"+String(s).padStart(2,"0")+","+String(ms).padStart(3,"0")}
function srt(a){return a.map(function(x,i){return (i+1)+"\n"+stamp(x.start)+" --> "+stamp(Math.max(x.end,x.start+.25))+"\n"+x.text+"\n"}).join("\n")}
function vtt(a){return "WEBVTT\n\n"+a.map(function(x){return stamp(x.start).replace(",",".")+" --> "+stamp(Math.max(x.end,x.start+.25)).replace(",",".")+"\n"+x.text+"\n"}).join("\n")}
function download(name,text,type){var a=document.createElement("a");a.href=URL.createObjectURL(new Blob([text],{type:type||"text/plain"}));a.download=name;a.click();setTimeout(function(){URL.revokeObjectURL(a.href)},1000)}
async function post(path,body){var r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}),j=await r.json().catch(function(){return {}});if(!r.ok)throw new Error(j.error||"Request failed");return j}
async function runJob(file,lang,diarize,status){
if(typeof uploadFile!=="function")throw new Error("Uploader unavailable. Refresh and retry.");
status.textContent="Uploading…";var up=await uploadFile(file,function(p){status.textContent="Uploading… "+Math.round(p*100)+"%"});
var duration=typeof mediaSeconds==="function"?await mediaSeconds(file):0;
status.textContent="Starting transcription…";var start=await post("/api/longstt",Object.assign({},up,{filename:file.name,language_code:lang,diarization:diarize,duration_sec:duration}));
for(var i=0;i<240;i++){await new Promise(function(r){setTimeout(r,3000)});var r=await fetch("/api/longsttstatus?job="+encodeURIComponent(start.job_id)),j=await r.json().catch(function(){return {}});if(!r.ok)throw new Error(j.error||"Status check failed");if(j.state==="Completed")return j;if(j.state==="Failed")throw new Error(j.error||"Transcription failed");status.textContent=j.state==="Queued"?"Queued…":"Transcribing…"}
throw new Error("This job is taking longer than expected. Check Projects later.")
}
tools.forEach(function(t){
var input=document.getElementById(t.id+"-file"),label=document.getElementById(t.id+"-label"),run=document.getElementById(t.id+"-run"),status=document.getElementById(t.id+"-status"),result=document.getElementById(t.id+"-result"),file=null;
input.onchange=function(){file=input.files[0]||null;label.textContent=file?file.name+" · "+(file.size/1048576).toFixed(1)+" MB":"No file selected"};
run.onclick=async function(){if(!file){status.textContent="Choose a file first.";return}run.disabled=true;result.hidden=true;try{
var data=await runJob(file,document.getElementById(t.id+"-lang").value,t.mode!=="subtitle",status),segs=data.segments||[],speakers=data.speakers||[];
if(t.mode==="repurpose"){
status.textContent="Generating content pack…";var pack=await post("/api/creator-insights",{transcript:data.transcript,language:data.language_code||"the original language"});
result.innerHTML="<h3>"+esc(pack.title||"Podcast content pack")+"</h3><p>"+esc(pack.summary||"")+"</p><h4>Key moments</h4>"+(pack.key_moments||[]).map(function(x){return "<div class='seg'><time>"+stamp(x.start_seconds).slice(3,8)+"</time><div><b>"+esc(x.title)+"</b><div>"+esc(x.reason)+"</div></div></div>"}).join("")+"<h4>Social captions</h4>"+(pack.captions||[]).map(function(x){return "<p class='textbox'>"+esc(x)+"</p>"}).join("")+"<h4>Show notes</h4><div class='textbox'>"+esc(pack.show_notes||"")+"</div><p>"+(pack.hashtags||[]).map(esc).join(" ")+"</p><button class='btn btn-ghost' id='rp-download'>Download content pack</button>";
document.getElementById("rp-download").onclick=function(){download("bhasavoice-podcast-content.txt",[pack.title,pack.summary,"KEY MOMENTS"].concat((pack.key_moments||[]).map(function(x){return x.start_seconds+"s - "+x.title+": "+x.reason}),["CAPTIONS"],pack.captions||[],["SHOW NOTES",pack.show_notes,(pack.hashtags||[]).join(" ")]).join("\n\n"))}
}else{
var transcript=data.transcript||"";
if(t.mode==="podcast"){
var groups={};speakers.forEach(function(x){var name=x.speaker||"Speaker";(groups[name]||(groups[name]=[])).push(x)});
var names=Object.keys(groups).sort(),count=names.length;
var analytics="<div class='card' style='padding:16px;margin:14px 0'><h3 style='margin:0 0 8px'>Speaker analytics</h3><div style='display:flex;gap:18px;flex-wrap:wrap'><div><b style='font-size:24px'>"+count+"</b><div class='note'>Speakers detected</div></div><div><b style='font-size:24px'>"+speakers.length+"</b><div class='note'>Speaker turns</div></div></div>";
if(!count)analytics+="<p class='note'>No diarized speaker data was returned. Try a clear recording with multiple speakers.</p>";
analytics+="</div>";
var timeline=names.map(function(name,i){var rows=groups[name].slice().sort(function(a,b){return (a.start||0)-(b.start||0)});return "<div class='card' style='padding:16px;margin:12px 0'><h3 style='margin:0 0 10px'>"+esc(name)+" <span class='note'>· "+rows.length+" turns</span></h3>"+rows.map(function(x){return "<div class='seg'><time>"+stamp(x.start).slice(3,8)+"–"+stamp(x.end).slice(3,8)+"</time><div>"+esc(x.text||"")+"</div></div>"}).join("")+"</div>"}).join("");
result.innerHTML="<div class='out-head'><span class='tag'>"+count+" speakers detected · "+speakers.length+" timestamped turns</span><div class='out-acts'><button class='chip-btn' id='ctxt'>TXT</button><button class='chip-btn' id='csrt'>SRT</button><button class='chip-btn' id='cjson'>JSON</button></div></div>"+analytics+"<h4>Full transcript</h4><div class='textbox'>"+esc(transcript)+"</div><h4>Speaker-wise timeline</h4>"+timeline;
}else{
result.innerHTML="<div class='out-head'><span class='tag'>"+segs.length+" word timestamps</span><div class='out-acts'><button class='chip-btn' id='ctxt'>TXT</button><button class='chip-btn' id='csrt'>SRT</button><button class='chip-btn' id='cjson'>JSON</button>"+(t.mode==="subtitle"?"<button class='chip-btn' id='cvtt'>VTT</button>":"")+"</div></div><div class='textbox'>"+esc(transcript)+"</div>";
}
document.getElementById("ctxt").onclick=function(){download("transcript.txt",transcript)};document.getElementById("csrt").onclick=function(){download("subtitles.srt",srt(segs))};document.getElementById("cjson").onclick=function(){download("transcript.json",JSON.stringify(data,null,2),"application/json")};var vb=document.getElementById("cvtt");if(vb)vb.onclick=function(){download("subtitles.vtt",vtt(segs),"text/vtt")}
}
result.hidden=false;status.textContent="Completed."
}catch(e){status.textContent=e.message;result.hidden=true}finally{run.disabled=false}}
});
})();