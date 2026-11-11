"""Encode only controller-owned captures; image bytes never enter JSON audit contexts."""
import base64
import json
from pathlib import Path


def messages(system,context,images=None,history=None):
    text=json.dumps(context,ensure_ascii=False)
    if not images:return [{'role':'system','content':system},{'role':'user','content':text}]
    if len(images)!=1:raise ValueError('Only the latest single screenshot is accepted')
    from .control import ROOT
    path=Path(images[0]).resolve()
    if not path.is_relative_to((ROOT/'runtime/p1-control').resolve()) or not path.is_file():raise ValueError('Image must be a controller-owned capture')
    from .visuals import prepare,load
    if path.parent.name=='views' and path.with_suffix('.json').is_file():view=load(path.parent,path.stem)
    else:view=prepare(path,ROOT/'runtime/p1-control/views',path.stem)
    raw=Path(view['image_path']).read_bytes()
    if len(raw)>2*1024*1024:raise ValueError('Model view exceeds 2MiB after sizing; request a smaller view')
    metadata={k:v for k,v in view.items() if k!='image_path'}
    context={**context,'visual_view':metadata}
    block={'type':'image_url','image_url':{'url':'data:image/png;base64,'+base64.b64encode(raw).decode('ascii')}}
    blocks=[block]
    if history is not None:
        scope=context.get('current_task_id') or context.get('file_workspace') or context.get('task_request') or 'single-task'
        history.reset_scope(str(scope));history.add(view['view_id'],metadata,block)
        context['visual_history']={'retained':len(history.blocks()),'removed':history.cutoff,'keep':history.keep,'interval':history.interval}
        # Keep stable image slots BEFORE the changing observation/context suffix.
        content=[*history.content_blocks(),{'type':'text','text':json.dumps(context,ensure_ascii=False)}]
    else:content=[{'type':'text','text':json.dumps(context,ensure_ascii=False)},*blocks]
    return [{'role':'system','content':system},{'role':'user','content':content}]
