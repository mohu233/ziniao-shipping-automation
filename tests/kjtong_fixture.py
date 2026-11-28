"""Offline Playwright page for the cross-border handoff regression tests."""

_HTML = r"""<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<title>跨境通测试替身</title>
<style>
body { font: 15px sans-serif; margin: 24px; }
button, input { margin: 5px; padding: 4px; }
table { border-collapse: collapse; width: 100%; }
th, td { border: 1px solid #ccc; padding: 6px; }
.el-table__body-wrapper { min-height: 22px; }
.sequence { display: inline-block; min-width: 26px; cursor: pointer; white-space: nowrap; }
.el-icon-rank { display: inline-block; width: 12px; height: 12px; }
.el-icon-rank::before { content: '\e6d1'; }
.el-loading-mask { background: #eee; width: 100%; min-height: 12px; }
.el-checkbox { display: inline-block; min-width: 22px; min-height: 18px; }
.el-checkbox__inner { display: inline-block; width: 14px; height: 14px; }
</style>
<h1>跨境通本地测试</h1>
<main id="app"></main>
<script>
const payload = __FIXTURE_PAYLOAD__;
const storageKey = 'kjtong-offline-state';
const app = document.getElementById('app');
const columns = ['', '项号', '母 SKU', '货号(SKU)', '条码(FNSKU)', '申报品名',
                 '数量(QTY)', '单价', '币种', 'HSCode', '申报要素'];
const freshState = () => ({ document: null, upload: [], packingUploads: [], catalog: [], receipts: [], actions: [],
                            merge: 0, drag: 0, searches: 0, save: 0, reopen: 0, cancel: 0 });
function state() { return JSON.parse(sessionStorage.getItem(storageKey) || 'null') || freshState(); }
function update(fn) { const data = state(); fn(data); sessionStorage.setItem(storageKey, JSON.stringify(data)); }
function esc(value) {
  return String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;').replaceAll("'", '&#39;');
}
function fileRecord(file) { return { name: file.name, size: file.size }; }
let rows = [], selected = [], shipData = null, rawTab = false, dragging = null;

function renderRoute() {
  update(data => data.actions.push(location.hash));
  if (location.hash === '#/SKUManage') {
    app.innerHTML = `
      <button id="import">批量导入</button>
      <section id="upload" role="dialog" aria-label="导入SKU" hidden>
        <button id="choose-file">点击上传文件</button><input id="push" type="file" hidden>
      </section>
      <div id="receipt" class="el-dialog" hidden>
        <div class="el-dialog__header">
          <span class="el-dialog__title">批量导入结果<span class="escClose">Esc关闭</span></span>
          <button class="el-dialog__headerbtn" id="close-receipt" aria-label="关闭">×</button>
        </div>
        <p id="import-status"></p>
      </div>`;
    document.getElementById('import').onclick = () => { document.getElementById('upload').hidden = false; };
    document.getElementById('choose-file').onclick = () => document.getElementById('push').click();
    function closeReceipt() {
      const receipt = document.getElementById('receipt');
      if (receipt && !receipt.hidden) {
        receipt.hidden = true;
        update(data => data.actions.push('receipt-closed'));
      }
    }
    document.getElementById('close-receipt').onclick = closeReceipt;
    document.onkeydown = event => { if (event.key === 'Escape') closeReceipt(); };
    document.getElementById('push').onchange = async ({target}) => {
      const [file] = target.files;
      if (!file) return;
      const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', await file.arrayBuffer()));
      const hash = [...digest].map(byte => byte.toString(16).padStart(2, '0')).join('');
      const status = document.getElementById('import-status');
      status.textContent = '导入失败';
      if (file.name === payload.push && hash === payload.pushSha256) {
        update(data => {
          const known = new Set(data.catalog);
          const updated = payload.skus.filter(sku => known.has(sku)).length;
          const added = payload.skus.length - updated;
          data.catalog = [...new Set([...data.catalog, ...payload.skus])];
          data.upload.push(fileRecord(file));
          data.receipts.push({added, updated});
          data.actions.push('imported');
          status.innerHTML = `<span>新增<span>${added}</span>个</span> / <span>更新<span>${updated}</span>个</span>`;
        });
      }
      document.getElementById('upload').hidden = true;
      document.getElementById('receipt').hidden = false;
    };
    return;
  }
  app.innerHTML = `
    <input id="search" placeholder="货件号"><button id="find">搜索</button>
    <button id="new-shipment">添加货件</button><div id="mask" class="el-loading-mask" hidden>加载中</div>
    <div class="el-table__body-wrapper"><table class="el-table__body"><tbody id="documents"></tbody></table></div>
    <div id="dialog" role="dialog" hidden></div>
    <div id="cancellation" role="dialog" aria-label="确认撤销货件" hidden>
      <p>确认撤销本次模拟货件</p><button id="confirm-cancel">确定撤销</button>
    </div>`;
  document.getElementById('find').onclick = () => {
    update(data => { data.searches += 1; data.actions.push('search'); });
    const mask = document.getElementById('mask');
    mask.hidden = false;
    setTimeout(() => { showDocuments(); mask.hidden = true; }, 115);
  };
  document.getElementById('new-shipment').onclick = () => {
    update(data => data.actions.push('new'));
    openEditor();
  };
  document.getElementById('confirm-cancel').onclick = () => {
    update(data => { data.document.status = '已撤销'; data.cancel += 1; });
    document.getElementById('cancellation').hidden = true;
    showDocuments();
  };
  showDocuments();
}
function showDocuments() {
  const doc = state().document;
  const query = document.getElementById('search').value;
  const list = document.getElementById('documents');
  list.innerHTML = doc && doc.fba.includes(query) ? `
    <tr><td>${esc(doc.fba)}</td><td>${esc(doc.status)}</td>
    <td>${doc.status === '已保存' ? '<button id="cancel-shipment">撤销货件</button>' : ''}</td></tr>` : '';
  if (list.firstChild) list.rows[0].cells[0].ondblclick = () => {
    update(data => data.reopen += 1);
    openEditor(doc);
  };
  const cancel = document.getElementById('cancel-shipment');
  if (cancel) cancel.onclick = () => { document.getElementById('cancellation').hidden = false; };
}
function openEditor(existing) {
  const panel = document.getElementById('dialog');
  panel.hidden = false;
  panel.setAttribute('aria-label', existing ? '编辑货件' : '添加货件');
  panel.innerHTML = `
    <input id="fba" placeholder="例如：FBA" value="${esc(existing?.fba)}">
    <input id="name" placeholder="请输入货号名称" value="${esc(existing?.name)}">
    <input id="boxes" placeholder="总箱数" value="${esc(existing?.boxes)}">
    <div class="el-descriptions-item"><span class="el-descriptions-item__label">电商企业</span>
      <input value="${esc(payload.enterprise)}"></div>
    ${Object.keys(payload.fields).map(label => `<div class="el-descriptions-item">
      <label class="el-descriptions-item__label" data-field="${esc(label)}">${esc(label)}</label>
      <input value="${esc(existing?.fields?.[label])}"></div>`).join('')}
    <input id="packing" class="el-upload__input" type="file" multiple>
    <button id="raw">原始数据</button><button id="declared">申报数据</button>
    <button id="merge-mothers">同母SKU合并</button><button id="merge-items">合并为一项</button>
    <button id="save">保存</button><div id="grid" class="el-table"></div>`;
  rawTab = false;
  rows = existing ? existing.rows : [];
  shipData = existing || null;
  selected = [];
  document.getElementById('packing').onchange = ({target}) => {
    const files = [...target.files].map(fileRecord);
    update(data => data.packingUploads.push(files));
    if (files.map(file => file.name).join('|') !== payload.packing.join('|') ||
        files.some(file => file.size === 0)) return;
    shipData = { imported: true };
    rows = payload.raw.slice();
    document.getElementById('boxes').value = payload.boxes;
    renderRows();
  };
  document.getElementById('raw').onclick = () => { rawTab = true; renderRows(); };
  document.getElementById('declared').onclick = () => { rawTab = false; renderRows(); };
  document.getElementById('merge-mothers').onclick = () => mergeRows(true);
  document.getElementById('merge-items').onclick = () => mergeRows(false);
  document.getElementById('save').onclick = () => {
    if (!shipData) return;
    const fba = document.getElementById('fba').value;
    const name = document.getElementById('name').value;
    const boxes = document.getElementById('boxes').value;
    const fields = Object.fromEntries([...panel.querySelectorAll('[data-field]')].map(label =>
      [label.dataset.field, label.nextElementSibling.value]));
    if (Object.entries(fields).some(([label, value]) =>
        !(payload.optionalFields || []).includes(label) && !value.trim())) return;
    update(data => { data.save += 1; data.document = { fba, name, boxes, rows, fields, status: '已保存' }; });
    panel.hidden = true;
    showDocuments();
  };
  renderRows();
}
function checkbox(index) {
  return `<label class="el-checkbox"><span class="el-checkbox__inner"></span><input type="checkbox" class="el-checkbox__original"
    data-index="${index}" ${selected.includes(index) ? 'checked' : ''}></label>`;
}
function renderRows() {
  const data = rawTab && shipData ? payload.raw : rows;
  const grid = document.getElementById('grid');
  grid.innerHTML = `
    <table class="el-table__header"><thead><tr>${columns.map((c, i) =>
      `<th>${i ? esc(c) : checkbox(-1)}</th>`).join('')}</tr></thead></table>
    <div class="el-table__body-wrapper"><table class="el-table__body"><tbody>
    ${data.map((row, i) => '<tr>' + columns.map((c, j) => {
        if (j === 0) return `<td>${checkbox(i)}</td>`;
        if (j === 1) {
          const icon = payload.rankIcon === false ? '' : '<i class="el-icon-rank"></i>';
          return `<td><div class="cell"><span class="sequence" data-row="${i}">${icon} ${i + 1}</span></div></td>`;
        }
        return `<td>${esc(row[c])}</td>`;
      }).join('') + '</tr>').join('')}</tbody></table></div>`;
  grid.querySelector('input[data-index="-1"]').onchange = ({target}) => {
    selected = target.checked ? data.map((_, i) => i) : [];
    grid.querySelectorAll('tbody input').forEach(input => { input.checked = target.checked; });
  };
  grid.querySelectorAll('tbody input').forEach(input => {
    input.onchange = () => {
      const index = Number(input.dataset.index);
      selected = input.checked ? [...selected, index] : selected.filter(i => i !== index);
    };
  });
  grid.querySelectorAll('.sequence').forEach(handle => {
    handle.onpointerdown = event => {
      if (event.button === 0) {
        event.preventDefault();
        dragging = Number(handle.dataset.row);
      }
    };
    const cell = handle.closest('td');
    cell.onpointerup = event => {
      const target = Number(handle.dataset.row);
      const bounds = cell.getBoundingClientRect();
      if (rawTab || dragging === null || target === dragging ||
          event.clientY >= bounds.top + bounds.height / 2) return;
      const [row] = rows.splice(dragging, 1);
      rows.splice(target, 0, row);
      dragging = null;
      update(data => data.drag += 1);
      renderRows();
    };
  });
  window.onpointerup = () => { dragging = null; };
}
function mergeRows(byMother) {
  if (rawTab || selected.length < 2 ||
      (!byMother && new Set(selected.map(i => rows[i].group)).size > 1)) return;
  const positions = new Set(selected);
  const result = [];
  const merged = new Map();
  rows.forEach((row, index) => {
    if (!positions.has(index)) { result.push(row); return; }
    const key = byMother ? row['母 SKU'] : row.group;
    if (!merged.has(key)) {
      const copy = { ...row };
      merged.set(key, copy);
      result.push(copy);
    } else {
      merged.get(key)['数量(QTY)'] += row['数量(QTY)'];
    }
  });
  if (result.length < rows.length) update(data => data.merge += 1);
  selected = [];
  rows = result;
  renderRows();
}
window.addEventListener('hashchange', renderRoute);
renderRoute();
</script>
</html>
"""
