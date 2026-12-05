'use strict';
const $ = (id) => document.getElementById(id);
const state = {jobId:null, pages:[], selected:new Set(), format:'pdf', displayLimit:35, polling:null, lastPhase:null, mode:'cloud', importFiles:[]};
function rememberJob(id){try{if(id)sessionStorage.setItem('pageharbor_job',id);else sessionStorage.removeItem('pageharbor_job')}catch{}}
function visible(node, show=true){node.classList.toggle('hidden', !show)}
function errorText(err){return (err && err.message) || String(err)}
async function api(url, options={}){
  const resp=await fetch(url, {...options, headers:{'Content-Type':'application/json',...options.headers}});
  let body;
  try{body=await resp.json()}catch{throw new Error('The server did not return a valid response.')}
  if(!resp.ok)throw new Error(body.error || `HTTP ${resp.status}`);
  return body;
}
function phase(which){
  for(const [i, id] of ['stepOne','stepTwo','stepThree'].entries()){
    const node=$(id);node.classList.toggle('active', i===which);node.classList.toggle('past', i<which);
  }
}
function updateSelection(){
  const count=state.selected.size;
  $('selectedCount').textContent=count;
  $('selectRatio').textContent=`${count} of ${state.pages.length} selected`;
  $('exportBtn').disabled=count===0;
  $('exportBtn').firstChild;
}
function drawPages(){
  const term=$('pageSearch').value.trim().toLowerCase();
  const filtered=state.pages.filter(p=>`${p.title} ${p.url}`.toLowerCase().includes(term));
  const shown=filtered.slice(0,state.displayLimit);
  const list=$('pageList');list.replaceChildren();
  if(!shown.length){const x=document.createElement('div');x.className='page-row';x.textContent='No matching pages. Try another search.';list.append(x)}
  for(const item of shown){
    const row=document.createElement('label');row.className='page-row';
    const check=document.createElement('input');check.type='checkbox';check.checked=state.selected.has(item.id);check.setAttribute('aria-label',`Select ${item.title}`);
    check.addEventListener('change',()=>{if(check.checked)state.selected.add(item.id);else state.selected.delete(item.id);updateSelection()});
    const body=document.createElement('span');body.className='page-row-body';
    const name=document.createElement('span');name.className='page-title';name.textContent=item.title;
    const link=document.createElement('div');link.className='page-url';link.textContent=item.url;body.append(name,link);
    row.append(check,body);
    if(item.kind==='chapter'){const tag=document.createElement('span');tag.className='chapter-tag';tag.textContent='Chapter';row.append(tag)}
    list.append(row);
  }
  visible($('loadMore'),filtered.length>state.displayLimit);
}
function setStatus(title, message, pct, detail='Please keep this tab open'){
  visible($('statusPanel'),true);
  $('statusTitle').textContent=title;
  $('statusText').textContent=message;
  $('progressFill').style.width=`${Math.max(0,Math.min(100,pct))}%`;
  $('progressPercent').textContent=`${pct}%`;
  $('progressDetail').textContent=detail;
}
function markError(text){
  clearInterval(state.polling);state.polling=null;
  visible($('statusPanel'),true);
  $('errorMessage').textContent=text;visible($('errorMessage'),true);
  $('statusIcon').textContent='!';
  $('statusTitle').textContent='Something prevented this download';
  visible($('resetBtn'),true);
  setBusy(false);
  visible($('downloadBtn'),false);visible($('reportBtn'),false);visible($('retryBtn'),state.pages.length>0);
}
function setBusy(busy){$('scanBtn').disabled=busy;$('importBtn').disabled=busy;$('cloudMode').disabled=busy;$('browserMode').disabled=busy;$('exportBtn').disabled=busy || state.selected.size===0;}
async function poll(){
  if(!state.jobId)return;
  try{
    const job=await api(`/api/jobs/${state.jobId}`);
    if(job.mode==='browser-import' && state.mode!=='browser') chooseMode('browser',false);
    if(job.pages && job.pages.length && !state.pages.length){
      state.pages=job.pages;state.selected=new Set(job.selection_ids||job.pages.map(p=>p.id));
      $('authorized').checked=true;$('foundCount').textContent=state.pages.length;
      $('modeBadge').textContent=job.mode==='chapter-directory'?'Chapters':job.mode==='direct-links'?'Direct links':'Website';
      if(job.image_limit && [...$('imageLimit').options].some(o=>Number(o.value)===job.image_limit))$('imageLimit').value=String(job.image_limit);
      if(job.export_page_limit && [...$('exportLimit').options].some(o=>Number(o.value)===job.export_page_limit))$('exportLimit').value=String(job.export_page_limit);
    }
    if(job.state==='scanning'){
      setStatus('Scanning website',job.step,job.progress||0,'Links are checked against site rules');
    }else if(job.state==='scanned'){
      clearInterval(state.polling);state.polling=null;
      state.pages=job.pages||[];
      state.selected=new Set(job.selection_ids||state.pages.map(x=>x.id));
      state.displayLimit=35;
      $('pageSearch').value='';
      $('foundCount').textContent=state.pages.length;
      $('scanSummary').textContent=`Scan complete · ${state.pages.length} pages found`;
      $('modeBadge').textContent=job.mode==='chapter-directory'?'Chapters':job.mode==='direct-links'?'Direct links':'Website';
      $('foundDescription').textContent=job.mode==='chapter-directory'? 'Detected chapter entry links. Next-page links will be followed during export; the total may be larger than this list.':'Same-site links found. Select only the reading entries you want. Explicit next-page links are followed during export.';
      visible($('resultPanel'),true);visible($('exportPanel'),true);visible($('statusPanel'),false);
      visible($('errorMessage'),false);visible($('downloadBtn'),false);visible($('reportBtn'),false);visible($('resetBtn'),false);
      updateSelection();drawPages();phase(1);setBusy(false);
      $('resultPanel').scrollIntoView({behavior:'smooth',block:'start'});
    }else if(job.state==='exporting'){
      setStatus('Preparing your download',job.step,job.progress||0,`${job.subpages||0} pages · ${job.images||0} image placements · ${job.unique_images||0} unique · ${job.missing_images||0} missing · ${job.cache_hits||0} cache hits`);
    }else if(job.state==='ready'){
      clearInterval(state.polling);state.polling=null;
      setStatus('Your file is ready',job.step,100,`${job.subpages ?? job.saved} pages · ${job.images||0} placements · ${job.unique_images||0} unique · ${job.missing_images||0} missing`);
      $('reportBtn').href=`/api/jobs/${state.jobId}/report`;visible($('reportBtn'),!!job.report);
      $('statusIcon').textContent='✓';
      $('downloadBtn').href=`/api/jobs/${state.jobId}/download`;
      $('downloadBtn').download=job.file_name;
      visible($('downloadBtn'),true);visible($('resetBtn'),true);visible($('retryBtn'),state.mode==='cloud' && state.pages.length>0);
      if(job.failed || job.warning_count){$('errorMessage').textContent=`${job.failed||0} page failures · ${job.missing_images||0} missing image placements · ${job.warning_count||0} warnings. Review the completeness report; missing text is not invented.`;visible($('errorMessage'),true)}
      setBusy(false);phase(2);
      $('statusPanel').scrollIntoView({behavior:'smooth',block:'center'});
    }else if(job.state==='error')markError(job.error||'The operation failed.');
  }catch(err){markError(errorText(err))}
}
function startPolling(){clearInterval(state.polling);state.polling=setInterval(poll,900);poll()}
$('scanForm').addEventListener('submit',async e=>{
  e.preventDefault();
  if(!$('authorized').checked){markError('Confirm you have permission to save the pages.');return}
  state.jobId=null;rememberJob(null);state.pages=[];state.selected.clear();
  visible($('resultPanel'),false);visible($('exportPanel'),false);visible($('downloadBtn'),false);visible($('reportBtn'),false);visible($('errorMessage'),false);visible($('resetBtn'),false);visible($('retryBtn'),false);
  setBusy(true);phase(0);$('statusIcon').textContent='↻';setStatus('Connecting to website','Checking site permissions...',1);
  try{
    const job=await api('/api/scan',{method:'POST',body:JSON.stringify({
      url:$('siteUrl').value,max_pages:Number($('pageLimit').value),depth:Number($('scanDepth').value),quick:$('quickScan').checked,authorized:true
    })});
    state.jobId=job.job_id;rememberJob(state.jobId);startPolling();
  }catch(err){markError(errorText(err))}
});
$('pageSearch').addEventListener('input',()=>{state.displayLimit=35;drawPages()});
$('selectAll').addEventListener('click',()=>{state.selected=new Set(state.pages.map(p=>p.id));updateSelection();drawPages()});
$('deselectAll').addEventListener('click',()=>{state.selected.clear();updateSelection();drawPages()});
$('loadMore').addEventListener('click',()=>{state.displayLimit+=50;drawPages()});
for(const btn of document.querySelectorAll('.format')){
  btn.addEventListener('click',()=>{
    state.format=btn.dataset.format;
    for(const item of document.querySelectorAll('.format')){
      const on=item===btn;item.classList.toggle('active',on);item.setAttribute('aria-checked',on?'true':'false');
    }
  });
}
$('exportBtn').addEventListener('click',async()=>{
  if(!state.jobId || !state.selected.size)return;
  visible($('errorMessage'),false);visible($('downloadBtn'),false);visible($('reportBtn'),false);visible($('resetBtn'),false);visible($('retryBtn'),false);
  setBusy(true);phase(2);$('statusIcon').textContent='↻';setStatus('Preparing your download','Starting the selected page export...',1);
  try{
    await api(`/api/jobs/${state.jobId}/export`,{method:'POST',body:JSON.stringify({
      format:state.format,ids:[...state.selected],image_limit:Number($('imageLimit').value),export_page_limit:Number($('exportLimit').value),authorized:$('authorized').checked
    })});
    startPolling();
    $('statusPanel').scrollIntoView({behavior:'smooth',block:'center'});
  }catch(err){markError(errorText(err))}
});
$('retryBtn').addEventListener('click',()=>{
  if(!state.pages.length)return;
  visible($('resultPanel'),true);visible($('exportPanel'),true);visible($('statusPanel'),false);visible($('retryBtn'),false);
  $('foundCount').textContent=state.pages.length;drawPages();updateSelection();setBusy(false);phase(1);
  $('exportPanel').scrollIntoView({behavior:'smooth',block:'start'});
});
$('resetBtn').addEventListener('click',()=>{
  clearInterval(state.polling);state.polling=null;state.jobId=null;rememberJob(null);
  visible($('resultPanel'),false);visible($('exportPanel'),false);visible($('statusPanel'),false);
  state.pages=[];state.selected.clear();setBusy(false);phase(0);
  $(state.mode==='browser'?'importForm':'scanForm').scrollIntoView({behavior:'smooth',block:'center'});
});

function chooseMode(mode, reset=true){
  state.mode=mode;
  for(const [id,active] of [['cloudMode',mode==='cloud'],['browserMode',mode==='browser']]){$(id).classList.toggle('active',active);$(id).setAttribute('aria-pressed',String(active));}
  visible($('cloudPanel'),mode==='cloud');visible($('importPanel'),mode==='browser');
  if(reset){clearInterval(state.polling);state.polling=null;state.jobId=null;rememberJob(null);state.pages=[];state.selected.clear();for(const id of ['resultPanel','exportPanel','statusPanel'])visible($(id),false);phase(0);setBusy(false)}
  $('stepOne').lastChild.textContent=mode==='browser'?' Import files':' Scan website';
}
$('cloudMode').addEventListener('click',()=>chooseMode('cloud'));
$('browserMode').addEventListener('click',()=>chooseMode('browser'));
function drawImportFiles(){
 const list=$('importOrder');list.replaceChildren();
 state.importFiles.forEach((f,i)=>{
   const row=document.createElement('div');row.className='import-file-row';
   const label=document.createElement('span');label.textContent=`${i+1}. ${f.name}`;row.append(label);
   for(const [shift,word] of [[-1,'Move up'],[1,'Move down']]){
      const btn=document.createElement('button');btn.type='button';btn.className='text-button';btn.textContent=shift<0?'↑':'↓';btn.setAttribute('aria-label',word+' '+f.name);btn.disabled=i+shift<0||i+shift>=state.importFiles.length;
      btn.addEventListener('click',()=>{[state.importFiles[i],state.importFiles[i+shift]]=[state.importFiles[i+shift],state.importFiles[i]];drawImportFiles()});row.append(btn);
   }
   list.append(row);
 });
}
$('importFiles').addEventListener('change',()=>{state.importFiles=Array.from($('importFiles').files);drawImportFiles()});
$('importForm').addEventListener('submit',async e=>{
 e.preventDefault();
 if(!$('importAuthorized').checked || !state.importFiles.length){markError('Choose saved files and confirm your permission.');return}
 if(state.importFiles.length>100 || state.importFiles.reduce((n,f)=>n+f.size,0)>16*1024*1024){markError('Select up to 100 files totaling at most 16 MiB.');return}
 clearInterval(state.polling);state.polling=null;state.jobId=null;rememberJob(null);state.pages=[];state.selected.clear();
 for(const id of ['resultPanel','exportPanel','downloadBtn','reportBtn','errorMessage','retryBtn','resetBtn'])visible($(id),false);
 setBusy(true);phase(2);$('statusIcon').textContent='↻';setStatus('Importing saved pages','Uploading to your PageHarbor server...',1);
 try{
  const data=new FormData();data.append('authorized','true');data.append('format',$('importFormat').value);data.append('title',$('importTitle').value);for(const f of state.importFiles)data.append('files',f,f.name);
  const response=await fetch('/api/import',{method:'POST',body:data});const job=await response.json();if(!response.ok)throw new Error(job.error||`HTTP ${response.status}`);
  state.jobId=job.job_id;rememberJob(state.jobId);startPolling();$('statusPanel').scrollIntoView({behavior:'smooth',block:'center'});
 }catch(err){markError(errorText(err))}
});
try{const prior=sessionStorage.getItem("pageharbor_job");if(prior && /^[0-9a-f]{32}$/.test(prior)){state.jobId=prior;setBusy(true);startPolling()}}catch{}
