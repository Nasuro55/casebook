'use strict';

const $ = id => document.getElementById(id);
const state = { config:null, files:[], busy:false, job:null, scope:'', type:'', patient:'', knowledge:'',
  sort:'newest', after:0, previous:[],
  next:null, route:0, list:0, poll:null, uploadJob:null };
const statuses = { uploading:'待上传', queued:'等待中', importing:'识别文件', verifying:'核对原件',
  analysing:'正在解析', complete:'已处理', needs_review:'部分待确认', failed:'处理失败',
  filed:'已入库', pending:'待确认' };
const reasons = { missing_name:'缺姓名', missing_date:'缺日期', photo_view:'照片视图待确认',
  name_conflict:'姓名来源有冲突', date_conflict:'日期来源有冲突', mineru_failed:'MinerU 解析失败',
  mineru_pending:'等待 PDF 解析', missing_original:'原件缺失', storage_error:'写入分类目录失败',
  encounter_date_conflict:'目录日期和检查日期不一致', patient_identity_conflict:'患者归属有冲突',
  invalid_pdf:'PDF 无法读取', invalid_dicom_header:'DICOM 文件头无法读取', invalid_image_header:'照片无法读取',
  unrecognized_format:'实际格式待确认',
  damaged_archive:'压缩包损坏', encrypted_member:'成员有密码', member_read_failed:'解包或校验失败',
  archive_depth_limit:'嵌套超过上限', archive_byte_limit:'解包大小超过上限', entry_limit:'目录项数量超过上限',
  archive_directory_limit:'压缩包目录超过上限', archive_adapter_needed:'本机缺少解包程序',
  unsafe_path:'包内路径无效', special_or_link:'成员是链接或特殊文件', directory_unreadable:'目录无法读取',
  stat_failed:'无法读取文件信息', source_read_failed:'原件读取失败', source_changed:'读取期间原件发生变化' };
const evidenceLabels = {filename:'文件名或目录名',document:'文档正文',dicom:'DICOM 检查头',
  exif:'照片拍摄日期',database:'总库关联资料',original:'总库中相同的原件',input:'上传时填写',confirmed:'人工确认'};

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function link(text, href, cls) {
  const node = el('a', text, cls);
  node.href = href;
  return node;
}
function button(text, action, cls='button') {
  const node = el('button', text, cls);
  node.type = 'button';
  node.onclick = action;
  return node;
}
function toast(text) {
  $('toast').textContent = text;
  $('toast').hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { $('toast').hidden = true; }, 6500);
}
async function api(path, method='GET', body) {
  const headers = { 'X-Casebook-Request':'1' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {method, headers, body:body === undefined ? undefined : JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) throw Error(typeof data.detail === 'string' ? data.detail : '请检查填写的信息');
  return data;
}
function renderSelection() {
  $('selection').hidden = !state.files.length;
  $('file-count').textContent = '已选择 ' + state.files.length + ' 份资料';
  $('submit').disabled = state.busy || !state.files.length;
  for (const id of ['pick-files','pick-folder','patient-name','material-date','clear']) $(id).disabled = state.busy;
  $('selected').replaceChildren(...state.files.slice(0,8).map(file => el('li',file.webkitRelativePath || file.name)));
  if (state.files.length > 8) $('selected').append(el('li','另有 ' + (state.files.length-8) + ' 份','hint'));
}
async function sameFileContent(left, right) {
  if (left === right) return true;
  const chunk = 1024 * 1024;
  for (let offset = 0; offset < left.size; offset += chunk) {
    const [a, b] = await Promise.all([left, right].map(file =>
      file.slice(offset, offset + chunk).arrayBuffer()));
    const expected = new Uint8Array(b);
    if (!new Uint8Array(a).every((byte, index) => byte === expected[index])) return false;
  }
  return true;
}
async function select(files,append=false) {
  if (state.busy || !state.config) return;
  const added = Array.from(files);
  const keepExisting = append && !added.some(file => file.webkitRelativePath) &&
    !state.files.some(file => file.webkitRelativePath);
  const picked = keepExisting ? [...state.files] : [];
  const candidates = new Map();
  for (const file of picked) {
    const key = fileKey(file.name, file.size, file.webkitRelativePath);
    if (!candidates.has(key)) candidates.set(key, []);
    candidates.get(key).push(file);
  }
  let duplicates = 0;
  state.busy = true;
  renderSelection();
  try {
    for (const file of added) {
      const key = fileKey(file.name, file.size, file.webkitRelativePath);
      const matches = candidates.get(key) || [];
      let duplicate = false;
      for (const prior of matches) {
        if (await sameFileContent(file, prior)) {
          duplicate = true;
          break;
        }
      }
      if (duplicate) {
        duplicates++;
      } else {
        matches.push(file);
        candidates.set(key, matches);
        picked.push(file);
      }
    }
    if (picked.length > (picked[0]?.webkitRelativePath ? state.config.max_folder_files : state.config.max_files) ||
        picked.some(file => file.size > state.config.max_file_bytes)) {
      toast('选中的文件数量或大小超出单批上限');
      return;
    }
    if (keepExisting && picked.length === state.files.length && duplicates) {
      toast('已跳过 ' + duplicates + ' 份重复文件');
      return;
    }
    state.files = picked;
    state.uploadJob = null;
    $('upload-message').textContent = duplicates ? '已跳过 ' + duplicates + ' 份重复文件' : '';
    $('upload-progress').hidden = true;
  } catch {
    toast('无法读取所选文件，请重新选择原件');
  } finally {
    state.busy = false;
    renderSelection();
  }
}
function put(job, slot, content, range, progress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', '/api/jobs/' + job + '/files/' + slot);
    xhr.setRequestHeader('X-Casebook-Request','1');
    xhr.setRequestHeader('Content-Type','application/octet-stream');
    if (range) xhr.setRequestHeader('Content-Range',range);
    xhr.upload.onprogress = event => progress(event.loaded);
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) return resolve();
      let data;
      try { data = JSON.parse(xhr.responseText); } catch { data = {}; }
      reject(Error(data.detail || '上传失败，请重试'));
    };
    xhr.onerror = () => reject(Error('与本机服务的连接中断，请重试'));
    xhr.send(content);
  });
}
function fileKey(name,size,path) { return JSON.stringify([name,size,path || null]); }
async function upload(job, chosen, show) {
  const lookup = new Map();
  for (const file of chosen) {
    const key = fileKey(file.name,file.size,file.webkitRelativePath);
    if (!lookup.has(key)) lookup.set(key,[]);
    lookup.get(key).push(file);
  }
  const total = Math.max(1,job.files.reduce((sum, record) => sum + record.size_bytes,0));
  const pending = [];
  const received = new Map();
  let bytes = 0, finished = 0;
  for (const record of job.files) {
    const offset = record.status === 'ready' ? record.size_bytes : record.received_bytes || 0;
    received.set(record.slot,offset);
    bytes += offset;
    if (record.status === 'ready') { finished++; continue; }
    const group = lookup.get(fileKey(record.filename,record.size_bytes,record.relative_path)) || [];
    const index = group.findIndex(file => record.modified_ms === null || file.lastModified === record.modified_ms);
    if (index < 0) throw Error('请重新选择本批原文件或原文件夹');
    const [file] = group.splice(index,1);
    pending.push({record,file});
  }
  const chunk = state.config.upload_chunk_bytes;
  const update = () => show('已上传 ' + finished + ' / ' + job.files.length + ' 份资料',bytes / total * 100);
  const send = async ({record,file}) => {
    let start = received.get(record.slot);
    const meter = loaded => {
      bytes += loaded - received.get(record.slot);
      received.set(record.slot,loaded);
      update();
    };
    if (!start && file.size <= chunk) await put(job.job_id,record.slot,file,null,meter);
    else while (start < file.size) {
      const end = Math.min(start+chunk,file.size);
      await put(job.job_id,record.slot,file.slice(start,end),
        'bytes ' + start + '-' + (end-1) + '/' + file.size,loaded => meter(start+loaded));
      start = end;
      meter(end);
    }
    finished++;
    meter(file.size);
  };
  let next = 0, failure = null;
  await Promise.all(Array.from({length:Math.min(pending.length,4)},async () => {
    while (!failure && next < pending.length) {
      const file = pending[next++];
      try { await send(file); }
      catch (error) { failure ??= error; }
    }
  }));
  if (failure) throw failure;
  await api('/api/jobs/' + job.job_id + '/start','POST');
}
$('pick-files').onclick = () => $('file-picker').click();
$('pick-folder').onclick = () => $('folder-picker').click();
$('clear').onclick = () => select([]);
for (const input of [$('file-picker'),$('folder-picker')]) {
  input.onchange = async () => {
    const files = Array.from(input.files);
    input.value = '';
    if (!files.length) return;
    if (!state.job || state.job.status !== 'uploading' || !location.hash.startsWith('#job/')) {
      select(files,input.id === 'file-picker');
      return;
    }
    $('resume').disabled = true;
    try {
      const job = await api('/api/jobs/' + state.job.job_id + '?files=true');
      await upload(job,files,(label,percent) => { $('job-message').textContent = label + ' · ' + Math.round(percent) + '%'; });
      await route();
    } catch (error) { toast(error.message); }
    finally { $('resume').disabled = false; }
  };
}
for (const eventName of ['dragover','dragleave','drop']) $('dropzone').addEventListener(eventName,event => {
  event.preventDefault();
  $('dropzone').toggleAttribute('data-dragging',eventName === 'dragover');
  if (eventName === 'drop' && event.dataTransfer.files.length) select(event.dataTransfer.files,true);
});
$('upload-form').onsubmit = async event => {
  event.preventDefault();
  if (state.busy || !state.files.length) return;
  state.busy = true;
  renderSelection();
  $('upload-progress').hidden = false;
  try {
    const job = state.uploadJob ? await api('/api/jobs/' + state.uploadJob + '?files=true') : await api('/api/jobs','POST',{
      patient_name:$('patient-name').value.trim() || null,material_date:$('material-date').value || null,
      files:state.files.map(file => ({name:file.name,size:file.size,relative_path:file.webkitRelativePath || null,
        modified_ms:file.lastModified >= 0 ? file.lastModified : null}))
    });
    state.uploadJob = job.job_id;
    await upload(job,state.files,(label,percent) => {
      $('upload-message').textContent = label + ' · ' + Math.round(percent) + '%';
      $('upload-progress').value = percent;
    });
    state.files = [];
    state.uploadJob = null;
    $('upload-progress').hidden = true;
    $('upload-message').textContent = '';
    location.hash = '#job/' + job.job_id;
  } catch (error) { $('upload-message').textContent = error.message; }
  finally { state.busy = false; renderSelection(); }
};
const mergeDialog = $('merge-dialog');
const mergeEntries = new Map(), mergeSources = new Map(), mergeSearches = new Map();
let mergeOptions = [], mergeFiles = null, mergeRevision = 0, mergeSaving = false, mergeTimer;
let pageFiles = [];
function pageAllSelected() {
  return pageFiles.length > 0 && pageFiles.every(item => mergeEntries.has(item.entry_id));
}
$('select-page').onclick = () => {
  const deselect = pageAllSelected();
  for (const item of pageFiles) {
    if (deselect) mergeEntries.delete(item.entry_id);
    else mergeEntries.set(item.entry_id, item);
  }
  updateMergeCount();
};
function updateMergeCount() {
  const total = mergeEntries.size + mergeSources.size + mergeSearches.size;
  const counts = [];
  if (mergeEntries.size) counts.push(`${mergeEntries.size.toLocaleString()} 份单独文件`);
  if (mergeSources.size) counts.push(`${mergeSources.size} 个来源`);
  if (mergeSearches.size) counts.push(`${mergeSearches.size} 组搜索结果`);
  const text = total ? '已选 ' + counts.join(' · ') : '尚未选择资料';
  $('table-selection').hidden = !total;
  $('table-selected-count').textContent = text;
  const manual = $('merge-kind').value === 'manual';
  $('merge-selection-count').textContent = manual ? `本次合并 ${mergeEntries.size.toLocaleString()} 份勾选文件` : text;
  $('merge-submit').disabled = mergeSaving || !(manual ? mergeEntries.size : total);
  $('merge-clear').disabled = mergeSaving || !total;
  $('select-page').disabled = !pageFiles.length;
  $('select-page').textContent = pageAllSelected() ? '取消本页全选' : '全选本页已入库文件';
  for (const check of $('material-rows').querySelectorAll('input[data-entry]'))
    check.checked = mergeEntries.has(Number(check.dataset.entry));
  const selections = $('merge-selected-searches');
  selections.hidden = manual || !mergeSearches.size;
  selections.replaceChildren(...Array.from(mergeSearches, ([revision, item]) => {
    const remove = button(`取消「${item.prefix}」全选（${item.total.toLocaleString()} 份）`, () => {
      mergeSearches.delete(revision);
      updateMergeCount();
      if (mergeFiles) showMergeFiles();
    }, 'text-button');
    remove.disabled = mergeSaving;
    return remove;
  }));
}
function showMergeSources() {
  const kind = $('merge-kind').value, box = $('merge-options');
  const query = $('merge-query').value.trim().toLowerCase();
  const rows = mergeOptions.filter(item => item.label.toLowerCase().includes(query));
  box.replaceChildren();
  for (const item of rows) {
    const label = el('label',undefined,'merge-option'), check = el('input'), text = el('span',item.label);
    const key = kind + ':' + item.id;
    check.type = 'checkbox';
    check.checked = mergeSources.has(key);
    check.disabled = mergeSaving;
    check.onchange = () => {
      if (check.checked) mergeSources.set(key,{kind,id:item.id});
      else mergeSources.delete(key);
      updateMergeCount();
    };
    const count = el('small',item.file_count.toLocaleString() + ' 份已入库资料');
    if (kind === 'batch' && item.added_at) count.append(' · ', timeElement(item.added_at));
    text.append(count);
    label.append(check,text);
    box.append(label);
  }
  if (!rows.length) box.append(el('p','当前没有符合条件的已入库资料','hint'));
}
function showMergeFiles() {
  const result = mergeFiles;
  const allSelected = mergeSearches.has(result.revision);
  const box = $('merge-options');
  $('merge-results-tools').hidden = !result.total;
  $('merge-match-count').textContent = `${result.total.toLocaleString()} 份匹配文件 · ` +
    `当前 ${result.offset + 1}–${result.offset + result.items.length}`;
  $('merge-all').textContent = allSelected ? '取消本组全选' : `全选 ${result.total.toLocaleString()} 份`;
  $('merge-all').disabled = mergeSaving;
  $('merge-pages').hidden = result.previous === null && result.next === null;
  $('merge-prev').disabled = mergeSaving || result.previous === null;
  $('merge-next').disabled = mergeSaving || result.next === null;
  box.replaceChildren(...result.items.map(item => {
    const label = el('label', undefined, 'merge-option');
    const check = el('input'), title = el('span', filename(item));
    check.type = 'checkbox';
    check.checked = allSelected || mergeEntries.has(item.entry_id);
    check.disabled = mergeSaving || allSelected;
    check.onchange = () => {
      if (check.checked) mergeEntries.set(item.entry_id, item);
      else mergeEntries.delete(item.entry_id);
      updateMergeCount();
    };
    const metadata = [item.patient_name, item.material_date, typeName(item)].filter(Boolean);
    if (item.raw_name !== filename(item)) metadata.push(item.raw_name);
    title.append(el('small', metadata.join(' · ')));
    label.append(check, title);
    return label;
  }));
  if (!result.items.length) box.append(el('p', '没有匹配的已入库文件，可换一个姓名前缀。', 'hint'));
}
async function readMergeFiles(offset=0) {
  const revision = ++mergeRevision, prefix = $('merge-query').value.trim();
  const oldResult = mergeFiles;
  const box = $('merge-options');
  mergeFiles = null;
  $('merge-results-tools').hidden = $('merge-pages').hidden = true;
  box.replaceChildren(el('p', '正在搜索已入库文件', 'hint'));
  try {
    const result = await api('/api/knowledge-bases/files?' + new URLSearchParams({prefix, offset}));
    if (revision !== mergeRevision || !mergeDialog.open) return;
    if (offset && oldResult?.revision !== result.revision) {
      $('merge-status').textContent = '匹配文件有变化，已返回第一页';
      await readMergeFiles();
      return;
    }
    mergeFiles = {...result, prefix};
    showMergeFiles();
    box.scrollTop = 0;
  } catch (error) {
    if (revision === mergeRevision && mergeDialog.open) box.replaceChildren(el('p', error.message, 'error'));
  }
}
function queueMergeFileSearch() {
  clearTimeout(mergeTimer);
  ++mergeRevision;
  mergeFiles = null;
  $('merge-results-tools').hidden = $('merge-pages').hidden = true;
  const hasQuery = !!$('merge-query').value.trim();
  $('merge-options').replaceChildren(el('p', hasQuery ? '正在搜索已入库文件' : '输入前缀后会列出匹配文件。', 'hint'));
  if (hasQuery) mergeTimer = setTimeout(readMergeFiles, 220);
}
async function readMergeSources() {
  const revision = ++mergeRevision, kind = $('merge-kind').value;
  mergeOptions = [];
  $('merge-options').replaceChildren(el('p','正在读取资料来源','hint'));
  try {
    const {sources} = await api('/api/knowledge-bases/sources?' + new URLSearchParams({kind}));
    if (revision !== mergeRevision || !mergeDialog.open) return;
    const active = kind === 'patient' ? state.patient : kind === 'library' ? state.knowledge : '';
    mergeOptions = sources.sort((left,right) => Number(right.id === active) - Number(left.id === active));
    showMergeSources();
  } catch (error) {
    if (revision === mergeRevision && mergeDialog.open)
      $('merge-options').replaceChildren(el('p',error.message,'error'));
  }
}
function changeMergeKind() {
  clearTimeout(mergeTimer);
  const query = $('merge-query'), byFile = $('merge-kind').value === 'files';
  query.value = '';
  const manual = $('merge-kind').value === 'manual';
  query.hidden = manual;
  $('merge-back-to-table').hidden = !manual;
  query.placeholder = byFile ? '输入患者姓名前缀，例如示例' : '搜索当前来源';
  query.setAttribute('aria-label', byFile ? '患者姓名或文件名前缀' : '搜索当前来源');
  $('merge-status').textContent = '';
  if (manual) {
    ++mergeRevision;
    mergeFiles = null;
    $('merge-results-tools').hidden = $('merge-pages').hidden = true;
    const box = $('merge-options');
    box.replaceChildren(...Array.from(mergeEntries.values(), item => {
      const row = el('label', undefined, 'merge-option'), check = el('input');
      check.type = 'checkbox';
      check.checked = true;
      check.onchange = () => {
        if (check.checked) mergeEntries.set(item.entry_id, item);
        else mergeEntries.delete(item.entry_id);
        updateMergeCount();
      };
      row.append(check, el('span', filename(item)));
      return row;
    }));
    if (!mergeEntries.size) box.append(el('p', '请先在分类目录勾选已入库的文件。', 'hint'));
  } else if (byFile) queueMergeFileSearch();
  else {
    mergeFiles = null;
    $('merge-results-tools').hidden = $('merge-pages').hidden = true;
    readMergeSources();
  }
  updateMergeCount();
}
$('merge-back-to-table').onclick = () => mergeDialog.close();
for (const opener of document.querySelectorAll('[data-open-merge]')) opener.onclick = () => {
  $('merge-kind').value = mergeEntries.size && !mergeSources.size && !mergeSearches.size ? 'manual' : 'files';
  mergeDialog.showModal();
  changeMergeKind();
  updateMergeCount();
};
$('merge-kind').onchange = changeMergeKind;
$('merge-query').oninput = event => {
  if (event.isComposing) return;
  if ($('merge-kind').value === 'files') queueMergeFileSearch();
  else showMergeSources();
};
$('merge-query').oncompositionend = () => {
  if ($('merge-kind').value === 'files') queueMergeFileSearch();
};
$('merge-query').onkeydown = event => {
  if (event.key !== 'Enter' || event.isComposing) return;
  event.preventDefault();
  if ($('merge-kind').value !== 'files' || !$('merge-query').value.trim()) return;
  clearTimeout(mergeTimer);
  readMergeFiles();
};
$('merge-prev').onclick = () => readMergeFiles(mergeFiles.previous);
$('merge-next').onclick = () => readMergeFiles(mergeFiles.next);
$('merge-all').onclick = () => {
  const {prefix, revision, total} = mergeFiles;
  if (mergeSearches.has(revision)) mergeSearches.delete(revision);
  else mergeSearches.set(revision, {prefix, total});
  updateMergeCount();
  showMergeFiles();
};
function clearMergeSelection() {
  mergeEntries.clear();
  mergeSources.clear();
  mergeSearches.clear();
  document.querySelectorAll('#material-rows input[type=checkbox], #merge-options input[type=checkbox]')
    .forEach(node => { node.checked = false; });
  updateMergeCount();
  if (mergeFiles) showMergeFiles();
}
$('merge-clear').onclick = $('clear-table-selection').onclick = clearMergeSelection;
$('close-merge').onclick = () => mergeDialog.close();
mergeDialog.oncancel = event => { if (mergeSaving) event.preventDefault(); };
mergeDialog.onclose = () => { clearTimeout(mergeTimer); ++mergeRevision; };
$('merge-form').onsubmit = async event => {
  event.preventDefault();
  const manual = $('merge-kind').value === 'manual';
  if (mergeSaving || !(mergeEntries.size || (!manual && (mergeSources.size || mergeSearches.size)))) return;
  const status = $('merge-status'), inputs = ['merge-name','merge-kind','merge-query','close-merge',
    'merge-all','merge-prev','merge-next','merge-back-to-table'].map($);
  mergeSaving = true;
  inputs.forEach(node => { node.disabled = true; });
  updateMergeCount();
  $('merge-options').querySelectorAll('input').forEach(node => { node.disabled = true; });
  status.textContent = '正在合并已入库资料';
  try {
    const library = await api('/api/knowledge-bases','POST',{
      name:$('merge-name').value.trim(), entries:[...mergeEntries.keys()], sources:manual ? [] : [...mergeSources.values()],
      file_searches:manual ? [] : Array.from(mergeSearches, ([revision, {prefix}]) => ({prefix, revision}))
    });
    clearMergeSelection();
    $('merge-name').value = '';
    mergeDialog.close();
    navigateLibrary({knowledge:library.knowledge_id,job:'',patient:'',type:'',query:'',status:''});
  } catch (error) { status.textContent = error.message; }
  finally {
    mergeSaving = false;
    inputs.forEach(node => { node.disabled = false; });
    $('merge-options').querySelectorAll('input').forEach(node => { node.disabled = false; });
    updateMergeCount();
    if (mergeFiles) showMergeFiles();
  }
};

function jobLabel(job) {
  return job.operation === 'merge_database' ? job.label.replace(/^合并知识库 · /, '合并数据库备份 · ') : job.label;
}
async function recent() {
  const jobs = await api('/api/jobs');
  $('recent-jobs').replaceChildren(...jobs.map(job => {
    const line = el('div',undefined,'recent-item');
    line.append(link(jobLabel(job),'#job/' + job.job_id),el('span',statuses[job.status] || job.status));
    return line;
  }));
  if (!jobs.length) $('recent-jobs').append(el('p','还没有入库批次','hint'));
}
async function showJob(id, revision) {
  const job = await api('/api/jobs/' + id);
  if (revision !== state.route) return;
  state.job = job;
  $('job-title').textContent = jobLabel(job);
  $('job-state').textContent = statuses[job.status] || job.status;
  $('job-state').className = 'pill ' + job.status;
  $('job-message').textContent = job.message;
  const inventory = job.result?.inventory;
  const merge = job.result?.merge;
  const folders = job.result?.patient_folders;
  const ledger = $('job-inventory');
  ledger.replaceChildren();
  ledger.hidden = !(inventory || merge || folders);
  if (inventory) {
    ledger.append(el('p',[
      ...(inventory.archives ? ['解包 ' + inventory.archives + ' 个压缩包'] : []),
      '读到 ' + inventory.files + ' 份资料','已归档 ' + inventory.filed + ' 份','待确认 ' + inventory.pending + ' 份',
      ...(inventory.unreadable ? ['扫描异常 ' + inventory.unreadable + ' 项'] : [])
    ].join(' · '),'hint'));
    if (inventory.issues.length) {
      const list = el('ul',undefined,'intake-issues');
      for (const item of inventory.issues) list.append(el('li',(item.path || '压缩包') + ' · ' +
        (reasons[item.reason] || item.reason)));
      if (inventory.unreadable > inventory.issues.length) list.append(el('li','另有 ' +
        (inventory.unreadable - inventory.issues.length) + ' 项扫描异常'));
      ledger.append(list);
    }
  }
  if (merge) ledger.append(el('p',merge.duplicate ? '该快照已登记。' :
    '新增 ' + merge.files_added + ' 份文件 · ' + merge.patients_added + ' 位患者 · ' + merge.parses_added + ' 条解析记录','hint'));
  if (folders) ledger.append(el('p','新增目录链接 ' + folders.added + ' 个 · 已有链接 ' + folders.reused + ' 个','hint'));
  $('open-batch').hidden = !['complete','needs_review'].includes(job.status);
  $('open-batch').textContent = job.operation === 'merge_database' ? '查看合并资料' :
    job.operation === 'patient_folders' ? '返回分类目录' : '查看本批资料';
  $('open-batch').href = job.operation === 'patient_folders' ? '#library' : '#library?job=' + id;
  $('retry').hidden = !(job.operation === 'intake' && ['failed','needs_review'].includes(job.status) ||
    job.operation === 'merge_database' && job.status === 'failed');
  $('resume').hidden = job.status !== 'uploading';
  if (['queued','importing','verifying','analysing'].includes(job.status)) {
    state.poll = setTimeout(() => showJob(id,revision).catch(error => toast(error.message)),1100);
  }
}
$('resume').onclick = async () => {
  try {
    const job = await api('/api/jobs/' + state.job.job_id + '?files=true');
    $(job.files.some(record => record.relative_path) ? 'folder-picker' : 'file-picker').click();
  } catch (error) { toast(error.message); }
};
$('retry').onclick = async () => {
  try { await api('/api/jobs/' + state.job.job_id + '/start?retry=true','POST'); await route(); }
  catch (error) { toast(error.message); }
};
$('organize').onclick = async () => {
  try { location.hash = '#job/' + (await api('/api/jobs/organize','POST')).job_id; }
  catch (error) { toast(error.message); }
};
$('organize-patients').onclick = async () => {
  try { location.hash = '#job/' + (await api('/api/jobs/patient-folders','POST')).job_id; }
  catch (error) { toast(error.message); }
};
async function copyPath(value) {
  try { await navigator.clipboard.writeText(value); toast('已复制文件夹路径'); }
  catch { toast('请选中路径文字并复制'); }
}
$('copy-path').onclick = () => copyPath(state.config.library_directory);
$('copy-patient-path').onclick = () => copyPath($('patient-path').textContent);
function patientPath(folder) {
  return state.config.patient_directory + '\\' + folder;
}
function typeName(item) {
  const type = state.config.types[item.type] || item.type;
  return item.view ? type + ' · ' + state.config.views[item.view] : type;
}
function filename(item) { return item.archive_path?.split('/').at(-1) || item.raw_name; }
function reasonLabel(item) { return item.reasons.map(code => reasons[code] || code).join(' · '); }
function timeElement(value) {
  const node = el('time',value.replace('T',' ').slice(0,16));
  node.dateTime = value;
  return node;
}
function libraryHash(changes={}) {
  const fields = {job:state.scope,patient:state.patient,type:state.type,knowledge:state.knowledge,sort:state.sort,
    status:$('status-filter').value,query:$('search').value.trim(),...changes};
  const params = new URLSearchParams(Object.entries(fields).filter(([,value]) => value));
  return '#library' + (params.size ? '?' + params : '');
}
function tableMessage(message) {
  pageFiles = [];
  updateMergeCount();
  const row = el('tr'), cell = el('td',message,'hint');
  cell.colSpan = 6;
  row.append(cell);
  $('material-rows').replaceChildren(row);
}
function navigateLibrary(changes,label='资料') {
  const destination = libraryHash(changes);
  if (destination === location.hash) {
    resetList();
    return;
  }
  ++state.list;
  tableMessage('正在读取' + label);
  $('prev').disabled = $('next').disabled = true;
  location.hash = destination;
}
$('sort-order').onchange = event => navigateLibrary({sort:event.target.value});
$('knowledge-picker').onchange = event => navigateLibrary({
  knowledge:event.target.value,job:'',patient:'',type:'',status:'',query:''
});
async function showKnowledgePicker() {
  const revision = state.route, {libraries} = await api('/api/knowledge-bases');
  if (revision !== state.route) return;
  const picker = $('knowledge-picker');
  const all = el('option','总数据库');
  all.value = '';
  picker.replaceChildren(all,...libraries.map(item => {
    const option = el('option',item.name);
    option.value = item.knowledge_id;
    return option;
  }));
  picker.value = state.knowledge;
  picker.hidden = !libraries.length;
}
async function cards() {
  const revision = state.route;
  const data = await api('/api/materials/summary?' + new URLSearchParams({
    job_id:state.scope,patient:state.patient,knowledge:state.knowledge
  }));
  if (revision !== state.route) return;
  if (data.patient) {
    $('library-label').textContent = data.patient.display_name + '的资料';
    if (data.patient.folder_name) $('patient-path').textContent = patientPath(data.patient.folder_name);
  }
  if (data.knowledge) $('library-label').textContent = data.knowledge.name + ' · ' +
    data.knowledge.file_count.toLocaleString() + ' 份已入库资料';
  const counts = new Map(data.types.map(row => [row.type,row]));
  $('type-cards').replaceChildren(...[['','全部文件'],...Object.entries(state.config.types)].map(([type,label]) => {
    const node = button(label,() => navigateLibrary({type},label),'type-card' + (state.type === type ? ' active' : ''));
    node.setAttribute('aria-pressed',String(state.type === type));
    const row = counts.get(type);
    if (row) node.append(el('small',row.files + ' 入库 · ' + row.pending + ' 待确认'));
    return node;
  }));
}
async function materials() {
  const token = ++state.list;
  const category = state.type;
  const query = new URLSearchParams({job_id:state.scope,type:state.type,state:$('status-filter').value,
    query:$('search').value.trim(),after:state.after,patient:state.patient,knowledge:state.knowledge,sort:state.sort});
  tableMessage('正在读取' + (state.config.types[category] || '资料'));
  $('prev').disabled = $('next').disabled = true;
  let data;
  try { data = await api('/api/materials?' + query); }
  catch (error) {
    if (token === state.list && !$('library-page').hidden) tableMessage('资料读取失败，可重新选择类别');
    throw error;
  }
  if (token !== state.list || $('library-page').hidden) return;
  const items = category ? data.items.filter(item => item.type === category) : data.items;
  $('material-rows').replaceChildren(...items.map(item => {
    const row = el('tr'), file = el('td'), details = el('td',typeName(item)), person = el('td',item.patient_name || '姓名待确认');
    const heading = el('div',undefined,'file-choice');
    if (item.state === 'filed') {
      const pick = el('input');
      pick.type = 'checkbox';
      pick.dataset.entry = item.entry_id;
      pick.checked = mergeEntries.has(item.entry_id);
      pick.setAttribute('aria-label','选择 ' + filename(item) + ' 用于合并');
      pick.onchange = () => {
        if (pick.checked) mergeEntries.set(item.entry_id, item);
        else mergeEntries.delete(item.entry_id);
        updateMergeCount();
      };
      heading.append(pick);
    }
    heading.append(el('strong',filename(item)));
    file.append(heading);
    if (item.archive_path) file.append(el('small',item.archive_path));
    details.append(el('small',item.format.toUpperCase()));
    if (!item.view && item.suggested_view) details.append(el('small','疑似 ' + state.config.views[item.suggested_view]));
    person.append(el('small',item.material_date || '日期待确认'));
    const timing = el('td',undefined,'row-time');
    timing.append(item.filed_at ? timeElement(item.filed_at) : el('span','—','hint'));
    if (item.filed_at_historical) timing.append(el('small','历史登记时间'));
    const status = el('td'), action = el('td');
    status.append(el('span',statuses[item.state],'pill ' + item.state));
    if (item.reasons.length) status.append(el('small',reasonLabel(item)));
    action.append(button('查看',() => detail(item.entry_id),'text-button'));
    row.append(file,details,person,timing,status,action);
    return row;
  }));
  pageFiles = items.filter(item => item.state === 'filed');
  updateMergeCount();
  if (!items.length) tableMessage('没有符合条件的资料');
  state.next = data.next;
  $('prev').disabled = !state.previous.length;
  $('next').disabled = state.next === null;
  $('page-number').textContent = (state.config.types[category] ? state.config.types[category] + ' · ' : '') +
    '第 ' + (state.previous.length + 1) + ' 页';
}
function resetList() {
  if ($('library-page').hidden) return;
  history.replaceState(null,'',libraryHash());
  state.after = 0;
  state.previous = [];
  materials().catch(error => toast(error.message));
}
$('prev').onclick = () => { state.after = state.previous.pop() || 0; materials().catch(error => toast(error.message)); };
$('next').onclick = () => {
  if (state.next === null) return;
  state.previous.push(state.after);
  state.after = state.next;
  materials().catch(error => toast(error.message));
};
$('status-filter').onchange = resetList;
let searchTimer;
$('search').oninput = () => { clearTimeout(searchTimer); searchTimer = setTimeout(resetList,260); };
$('close-detail').onclick = () => $('detail').close();
$('detail').onclick = event => { if (event.target === $('detail')) $('detail').close(); };
function field(form, text, input) {
  const label = el('label',text);
  label.append(input);
  form.append(label);
  return input;
}
function input(type,value) {
  const node = el('input');
  node.type = type;
  node.value = value || '';
  node.required = true;
  return node;
}
function confirmation(item, base, box) {
  const form = el('form',undefined,'detail-form');
  const name = field(form,'患者姓名',input('text',item.patient_name));
  name.maxLength = 100;
  if (item.patient_name && evidenceLabels[item.evidence.name])
    name.parentElement.append(el('small','来自' + evidenceLabels[item.evidence.name],'hint'));
  const day = field(form,'资料日期',input('date',item.material_date));
  if (item.material_date && evidenceLabels[item.evidence.date])
    day.parentElement.append(el('small','来自' + evidenceLabels[item.evidence.date],'hint'));
  let view;
  if (item.modality === 'image') {
    view = field(form,'照片视图',el('select'));
    view.required = true;
    for (const [value,label] of [['','请选择'],...Object.entries(state.config.views)]) {
      const option = el('option',label); option.value = value; view.append(option);
    }
    view.value = item.view || '';
  }
  const submit = el('button','确认并入库','button primary');
  submit.type = 'submit';
  form.append(submit);
  form.onsubmit = async event => {
    event.preventDefault();
    submit.disabled = true;
    try {
      await api(base + '/complete','POST',{patient_name:name.value,material_date:day.value,view:view?.value || null});
      await Promise.all([cards(),materials()]);
      await detail(item.entry_id);
    } catch (error) { toast(error.message); }
    finally { submit.disabled = false; }
  };
  box.append(form);
}
function toothEvidence(report, base, box) {
  const section = el('section',undefined,'tooth-evidence');
  const checked = report.pages_checked?.length || 0;
  const detections = report.detections || [];
  const resolved = detections.filter(item => item.anchor_status === 'resolved').length;
  const mode = report.recognizer === 'glyph-templates' ? ' · 本机字形识别' : '';
  section.append(el('h3','牙位识别'),el('p','已检查 ' + checked + ' 页 · 已回填 ' + resolved +
    ' 处' + (detections.length > resolved ? ' · 待核对 ' + (detections.length - resolved) + ' 处' : '') + mode,'hint'));
  if (!detections.length) section.append(el('p','本次未检测到牙位十字符号。','hint'));
  const labels = ['左上','右上','左下','右下'];
  for (const item of detections) {
    const card = el('article',undefined,'tooth-card');
    const info = el('div');
    const stateLabel = item.anchor_status === 'resolved' ? '已回填' : '待核对';
    info.append(el('p','第 ' + item.page + ' 页 · ' + stateLabel,'hint'));
    if (item.notation) info.append(el('code',item.notation));
    const numbers = (item.tooth_numbers || []).flat();
    if (numbers.length) info.append(el('p',(item.anchor_status === 'resolved' ? '牙号 ' : '疑似牙号 ') + numbers.join('、')));
    const quadrants = (item.quadrants || []).map((value,i) => labels[i] + ' ' +
      (value == null ? '待核对' : value || '空'));
    if (quadrants.length) info.append(el('p',quadrants.join(' · '),'hint'));
    card.append(info);
    if (/^p[0-9]{4,}_d[0-9]{3}$/.test(item.detection_id || '')) {
      const source = base + '/fdi/crops/' + item.detection_id + '.png';
      const crop = el('img',undefined,'tooth-crop');
      crop.src = source;
      crop.loading = 'lazy';
      crop.alt = '第 ' + item.page + ' 页的原始符号裁图';
      const original = link('',source,'tooth-original');
      original.target = '_blank';
      original.rel = 'noopener';
      original.append(crop);
      card.append(original);
    }
    section.append(card);
  }
  for (const warning of report.warnings || []) section.append(el('p',warning,'hint'));
  box.append(section);
}
function fdiButton(item,base,actions,box) {
  const button = el('button',item.fdi ? '重新识别牙位' : '识别牙位','button');
  const status = el('span',undefined,'hint');
  status.setAttribute('aria-live','polite');
  actions.append(button,status);
  button.onclick = async () => {
    button.disabled = true;
    status.textContent = '正在提交牙位识别';
    try {
      let job = await api(base + '/fdi','POST');
      while (['queued','analysing'].includes(job.status) && box.isConnected &&
             button.isConnected && $('detail').open) {
        status.textContent = job.message;
        await new Promise(resolve => setTimeout(resolve,1200));
        job = await api('/api/jobs/' + job.job_id);
      }
      if (!button.isConnected || !$('detail').open) return;
      if (job.status === 'complete') await detail(item.entry_id);
      if (job.status === 'failed') status.textContent = job.message;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  };
}
let detailRevision = 0;
async function detail(id) {
  const base = '/api/materials/' + id, box = $('detail-content');
  const revision = ++detailRevision;
  box.replaceChildren(el('p','正在打开资料','hint'));
  if (!$('detail').open) $('detail').showModal();
  try {
    const item = await api(base);
    if (!$('detail').open || revision !== detailRevision) return;
    box.replaceChildren(el('h3',filename(item)),
      el('p',[typeName(item),item.patient_name,item.material_date].filter(Boolean).join(' · '),'detail-meta'));
    if (item.detected_extension || item.format === 'unknown') {
      const detected = item.format === 'unknown' ? '实际格式待确认'
        : '实际格式为 ' + item.detected_extension.slice(1).toUpperCase();
      box.append(el('p', '原文件名 ' + item.raw_name + ' · ' + detected, 'hint'));
    }
    if (item.archive_path) box.append(el('code',item.archive_path));
    if (item.filed_at) {
      const timing = el('p',item.filed_at_historical ? '历史登记时间 ' : '入库时间 ','detail-meta');
      timing.append(timeElement(item.filed_at),'（UTC+8）');
      box.append(timing);
    }
    if (item.state === 'filed' && item.evidence.date === 'original')
      box.append(el('p','日期沿用总库中相同原件的记录。','hint'));
    if (item.reasons.length) box.append(el('p',reasonLabel(item),'hint'));
    if (item.suggested_view && !item.view) box.append(el('p','模型建议 · ' + state.config.views[item.suggested_view],'hint'));
    if (item.modality === 'image') {
      const photo = el('img',undefined,'preview');
      photo.src = base + '/preview';
      photo.alt = '当前照片原件';
      box.append(photo);
    }
    const actions = el('div',undefined,'actions');
    actions.append(link('下载原件',base + '/file','button'));
    if (item.mineru) actions.append(link('下载 MinerU 文本',base + '/parsed-text','button'));
    if (item.fdi) actions.append(link('下载牙位解析包',base + '/fdi/package','button'));
    if (item.archive_patient_id) actions.append(link('查看该患者全部资料','#library?' +
      new URLSearchParams({patient:item.archive_patient_id}),'button'));
    if (item.patient_folder) actions.append(button('复制患者文件夹路径',() => copyPath(patientPath(item.patient_folder))));
    if (item.can_parse_fdi) fdiButton(item,base,actions,box);
    box.append(actions);
    if (item.fdi) toothEvidence(item.fdi,base,box);
    if (item.mineru) box.append(el('p','MinerU · ' + item.mineru.page_count + ' 页','hint'),el('pre',item.mineru.excerpt,'excerpt'));
    else if (item.analysis?.records.length) box.append(el('pre',item.analysis.records.map(row =>
      row.ref + '  ' + row.text).join('\n'),'excerpt'));
    if (item.state !== 'filed') confirmation(item,base,box);
  } catch (error) {
    if (revision === detailRevision) box.replaceChildren(el('p',error.message,'error'));
  }
}
async function route() {
  const revision = ++state.route;
  ++state.list;
  clearTimeout(state.poll);
  const [raw,params] = (location.hash.slice(1) || 'upload').split('?');
  const page = raw === 'master' ? 'library' : raw;
  state.job = null;
  for (const name of ['upload','job','library']) $(name + '-page').hidden = true;
  $('nav-upload').classList.toggle('active',page !== 'library');
  $('nav-library').classList.toggle('active',page === 'library');
  if ($('detail').open) $('detail').close();
  try {
    if (!state.config) {
      state.config = await api('/api/config');
      $('connection').textContent = '本机运行';
      $('library-path').textContent = state.config.library_directory;
      $('patient-path').textContent = state.config.patient_directory;
      if (!state.config.photo_recognition) $('photo-guide').textContent = '照片分类器尚未就绪，视图可人工确认。';
    }
    if (revision !== state.route) return;
    if (page === 'library') {
      $('library-page').hidden = false;
      const filters = new URLSearchParams(params || '');
      state.scope = filters.get('job') || '';
      state.patient = filters.get('patient') || '';
      state.knowledge = filters.get('knowledge') || '';
      state.sort = filters.get('sort') === 'oldest' ? 'oldest' : 'newest';
      $('sort-order').value = state.sort;
      state.type = Object.hasOwn(state.config.types,filters.get('type')) ? filters.get('type') : '';
      $('all-files').hidden = !(state.scope || state.patient || state.knowledge);
      $('organize').hidden = !!(state.scope || state.knowledge);
      $('patient-path').textContent = state.config.patient_directory;
      $('library-label').textContent = state.scope ? '当前批次的分类和入库结果。' : '按文件类型查看已入库和待确认的资料。';
      $('search').value = (filters.get('query') || '').slice(0,100);
      $('status-filter').value = ['filed','pending'].includes(filters.get('status')) ? filters.get('status') : '';
      state.after = 0;
      state.previous = [];
      await Promise.all([cards(),materials(),showKnowledgePicker()]);
      const entry = filters.get('entry');
      if (revision === state.route && /^\d+$/.test(entry || '')) await detail(Number(entry));
    } else if (/^job\/[0-9a-f]{32}$/.test(page)) {
      $('job-page').hidden = false;
      $('job-title').textContent = '正在读取批次';
      await showJob(page.slice(4),revision);
    } else {
      $('upload-page').hidden = false;
      await recent();
    }
  } catch (error) {
    $('connection').textContent = '请检查本机服务';
    $('connection').classList.add('offline');
    if (['upload','library'].includes(page)) $(page + '-page').hidden = false;
    toast(error.message);
  }
}
window.addEventListener('hashchange',route);
route();
