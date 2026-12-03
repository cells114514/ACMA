"""M6 admin API + isolated management page (first version).

The router is mounted only by the isolated preview app; production wiring is a
separate, explicit decision. All mutations require an explicit confirmation and
never impersonate a full delete with the forget endpoint.
"""
import json
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

PAGE = """<!doctype html><html lang="zh"><meta charset="utf-8">
<title>ACMA 记忆管理（隔离预览）</title>
<style>body{font:14px/1.6 system-ui;margin:24px;max-width:1100px}table{border-collapse:collapse;width:100%}
td,th{border:1px solid #ccc;padding:4px 8px;vertical-align:top}button{margin-right:6px}code{font-size:12px}
section{margin-bottom:28px}h1{font-size:20px}.warn{color:#a33}pre{white-space:pre-wrap}</style>
<h1>ACMA 记忆管理（隔离预览）</h1>
<p class="warn">仅连接隔离数据库；正式库与正式服务不在本页操作范围内。</p>
<p id="status" role="status">加载中…</p>
<section><h2>分层状态</h2><pre id="layers"></pre></section>
<section><h2>语义事实</h2><table><thead><tr><th>主体</th><th>谓词=值</th><th>状态</th><th>来源</th><th>操作</th></tr></thead><tbody id="facts"></tbody></table>
<p>隐藏只影响检索展示；遗忘索引会写抑制记录并保留墓碑；完整删除仅对支持的层提供，历史层会明确拒绝。</p></section>
<section><h2>事实详情</h2><pre id="detail">点击一行查看来源、有效时间、依赖与审计。</pre></section>
<section><h2>隐藏项</h2><pre id="hidden"></pre></section>
<section><h2>反思作业</h2><table><thead><tr><th>作业</th><th>状态</th><th>结果</th></tr></thead><tbody id="jobs"></tbody></table><pre id="jobdetail">点击作业查看回执。</pre></section>
<section><h2>反思用量</h2><pre id="usage"></pre></section>
<div id="selftest"></div>
<script>
const api=async(p,o={})=>{const r=await fetch(p,{headers:{'content-type':'application/json'},...o});const t=await r.text();
 let v;try{v=JSON.parse(t)}catch{v=t}if(!r.ok){alert(JSON.stringify(v));throw new Error('HTTP '+r.status)}return v};
const el=(tag,text)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=String(text);return node};
let facts=[];
function clear(){facts=[];document.getElementById('facts').textContent='';document.getElementById('jobs').textContent='';
 document.getElementById('layers').textContent='';document.getElementById('hidden').textContent='';document.getElementById('usage').textContent='';}
async function load(){
 try{
  const layers=await api('/memory/layers');document.getElementById('layers').textContent=JSON.stringify(layers,null,2);
  const hidden=await api('/memory/hidden');document.getElementById('hidden').textContent=JSON.stringify(hidden,null,2);
  const usage=await api('/memory/usage');document.getElementById('usage').textContent=JSON.stringify(usage,null,2);
  const page=await api('/memory/semantic');facts=page.items;
  const tbody=document.getElementById('facts');tbody.textContent='';
  for(const f of facts){const tr=el('tr');tr.onclick=()=>show(f.id);
   tr.appendChild(el('td',f.entity_name||f.subject));tr.appendChild(el('td',`${f.predicate} = ${f.value}`));
   tr.appendChild(el('td',f.status+(f.hidden?' · 已隐藏':'')));
   const source=el('td');const code=el('code',(f.source_refs||[]).join(', '));source.appendChild(code);tr.appendChild(source);
   const actions=el('td');
   const add=(label,path,body)=>{const b=el('button',label);b.onclick=async(e)=>{e.stopPropagation();
     if(!window.confirm(`确认${label} ${f.predicate}？范围：${f.subject} / ${f.predicate}；来源 ${ (f.source_refs||[]).join(', ')||'无' }`))return;
     try{await api(path,{method:'POST',body:JSON.stringify({id:f.id,layer:'semantic',reason:'界面'+label+'操作',confirm:true,...body})});await load();}
     catch(err){document.getElementById('status').textContent='操作失败：'+String(err);}};return b};
   actions.appendChild(add('隐藏','/memory/hide',{}));actions.appendChild(add('恢复','/memory/restore',{}));
   actions.appendChild(add('遗忘索引','/memory/forget',{}));actions.appendChild(add('完整删除','/memory/delete',{}));
   tr.appendChild(actions);tbody.appendChild(tr);}
  const jobs=await api('/memory/jobs');const jbody=document.getElementById('jobs');jbody.textContent='';
  for(const job of jobs.items){const tr=el('tr');tr.onclick=()=>showJob(job.id);
   tr.appendChild(el('td',job.id));tr.appendChild(el('td',job.state));tr.appendChild(el('td',JSON.stringify(job.result||{})));
   jbody.appendChild(tr);}
  document.getElementById('status').textContent='已连接隔离记忆后端';
 }catch(error){clear();document.getElementById('status').textContent='加载失败：'+String(error)+'（旧数据已清除）';}
}
async function show(id){try{const v=await api('/memory/semantic/'+encodeURIComponent(id));
 document.getElementById('detail').textContent=JSON.stringify(v,null,2);}
 catch(error){document.getElementById('detail').textContent='详情加载失败：'+String(error);}}
async function showJob(id){try{const v=await api('/memory/jobs/'+encodeURIComponent(id));
 document.getElementById('jobdetail').textContent=JSON.stringify(v,null,2);}
 catch(error){document.getElementById('jobdetail').textContent='作业详情失败：'+String(error);}}
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
if(new URLSearchParams(location.search).has('selftest')){
 window.confirm=()=>true;
 document.getElementById('selftest').textContent='SELFTEST RUNNING';
 setTimeout(async()=>{
  try{
   const before=await api('/memory/semantic');const id=before.items[0].id;
   document.querySelector('#facts tr:nth-child(1) td:nth-child(5) button:nth-child(1)').click();
   await wait(700);
   const hidden=(await api('/memory/hidden')).items.some(item=>item.memory_id===id);
   document.querySelector('#facts tr:nth-child(1) td:nth-child(5) button:nth-child(2)').click();
   await wait(700);
   const restored=(await api('/memory/semantic')).items.some(item=>item.id===id);
   document.getElementById('selftest').textContent=(hidden&&restored)?'SELFTEST PASS':('SELFTEST FAIL hidden='+hidden+' restored='+restored+' id='+id);
  }catch(error){document.getElementById('selftest').textContent='SELFTEST ERROR '+String(error);}
 },800);
}
load();
</script></html>"""


def _value(payload, name, *, required=True, limit=200):
    value = payload.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise HTTPException(400, '字段 %s 非法' % name)
    return value.strip()


def create_memory_admin_router(*, history, semantic, jobs, admin, meter, settings):
    router = APIRouter()

    @router.get('/memory-admin', response_class=HTMLResponse)
    def page():
        return PAGE

    @router.get('/memory/layers')
    def layers():
        inventory = admin.inventory()
        counts = {}
        with jobs.db() as db:
            for state, amount in db.execute('SELECT state,count(*) FROM jobs WHERE scope=? GROUP BY state',
                                            (jobs.scope,)):
                counts[state] = amount
        return {'layers': inventory['layers'], 'jobs': counts,
                'reflection': {'enabled': settings.enabled, 'mode': settings.mode,
                               'value': {k: v for k, v in settings.value.items() if k != 'reasoning_effort'}},
                'readonly': True}

    @router.get('/memory/semantic')
    def semantic_list(state: str | None = None, limit: int = Query(50, ge=1, le=200)):
        clauses = ['a.scope=?']; arguments = [semantic.scope]
        if state:
            if state not in {'valid', 'pending', 'conflict', 'expired', 'invalidated'}:
                raise HTTPException(400, '未知状态')
            clauses.append('a.status=?'); arguments.append(state)
        with semantic.db() as db:
            rows = db.execute('SELECT a.*,e.name AS entity_name FROM assertions a '
                              'LEFT JOIN entities e ON e.scope=a.scope AND e.id=a.subject '
                              'WHERE ' + ' AND '.join(clauses) + ' ORDER BY a.updated_at DESC LIMIT ?',
                              (*arguments, limit)).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item['source_refs'] = json.loads(item['source_refs'])
            item['source_types'] = json.loads(item['source_types'] or '[]')
            item['value'] = item.pop('object_value')
            item['hidden'] = admin.is_hidden(item['id'], 'semantic')
            items.append(item)
        return {'items': items, 'limit': limit, 'readonly': True}

    @router.get('/memory/semantic/{identifier}')
    def semantic_detail(identifier: str):
        try:
            value = semantic.assertion(identifier)
        except KeyError:
            raise HTTPException(404, '断言不存在')
        report = admin.dependencies(identifier)
        value['dependencies'] = report['dependents']
        value['dependency_complete'] = report.get('complete', True)
        value['dependency_unavailable'] = report.get('unavailable', [])
        value['hidden'] = admin.is_hidden(identifier, 'semantic')
        value['audit'] = admin.audit(identifier)
        return value

    @router.get('/memory/hidden')
    def hidden():
        return {'items': admin.hidden(), 'readonly': True}

    @router.post('/memory/hide')
    def hide(payload: dict):
        if payload.get('confirm') is not True:
            raise HTTPException(409, '隐藏需要明确确认')
        identifier = _value(payload, 'id')
        layer = payload.get('layer', 'semantic')
        if layer not in {'semantic', 'world', 'goal', 'history'}:
            raise HTTPException(400, '未知层')
        try:
            return admin.hide(identifier, layer, reason=_value(payload, 'reason'))
        except ValueError as error:
            raise HTTPException(409, str(error))

    @router.post('/memory/restore')
    def restore(payload: dict):
        if payload.get('confirm') is not True:
            raise HTTPException(409, '恢复需要明确确认')
        try:
            return admin.restore(_value(payload, 'id'), payload.get('layer', 'semantic'))
        except ValueError as error:
            raise HTTPException(409, str(error))

    @router.post('/memory/forget')
    def forget(payload: dict):
        if payload.get('confirm') is not True:
            raise HTTPException(409, '遗忘需要明确确认')
        layer = payload.get('layer', 'semantic')
        if layer not in {'semantic', 'history'}:
            raise HTTPException(409, '该层不支持遗忘索引：' + str(layer))
        try:
            return admin.forget_index(_value(payload, 'id'), layer, reason=_value(payload, 'reason'))
        except ValueError as error:
            raise HTTPException(409, str(error))

    @router.post('/memory/delete')
    def delete(payload: dict):
        if payload.get('confirm') is not True:
            raise HTTPException(409, '完整删除需要明确确认')
        layer = payload.get('layer', 'semantic')
        if layer != 'semantic':
            raise HTTPException(409, '该层不支持完整删除，只能隐藏或遗忘索引')
        try:
            return admin.delete(_value(payload, 'id'), layer, reason=_value(payload, 'reason'),
                                confirm=True)
        except ValueError as error:
            raise HTTPException(409, str(error))

    @router.get('/memory/jobs')
    def job_list(state: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return {'items': [{k: v for k, v in job.items() if k not in {'input_snapshot', 'message_snapshot',
                                                                     'event_snapshot', 'result'}} |
                          {'result': job.get('result')} for job in jobs.jobs(state=state, limit=limit)],
                'readonly': True, 'automatic_retry': False}

    @router.get('/memory/jobs/{identifier}')
    def job_detail(identifier: str):
        try:
            job = jobs.job(identifier)
        except KeyError:
            raise HTTPException(404, '作业不存在')
        return {'job': job, 'receipts': jobs.receipts(identifier),
                'events': jobs.events(identifier),
                'note': 'receipts 仅来自 job_writes；events 不可替代写回执；unknown 不自动重放',
                'readonly': True}

    @router.get('/memory/status')
    def status():
        return {'enabled': settings.enabled, 'mode': settings.mode,
                'value': {k: v for k, v in settings.value.items() if k != 'reasoning_effort'},
                'readonly': True}

    @router.get('/memory/usage')
    def usage():
        return meter.summary()

    return router


def create_preview_app(*, history, semantic, jobs, admin, meter, settings):
    app = FastAPI(title='ACMA memory admin preview')
    app.include_router(create_memory_admin_router(history=history, semantic=semantic, jobs=jobs,
                                                  admin=admin, meter=meter, settings=settings))
    return app
