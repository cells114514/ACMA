"""Registered user images, separate from live controller screenshots."""
import base64
import io
import json
from pathlib import Path
import uuid


def initialize(history):
    with history.db() as db:db.execute('CREATE TABLE IF NOT EXISTS uploads(id TEXT PRIMARY KEY,generation TEXT,name TEXT,path TEXT,created TEXT)')


def upload(history,value):
    from PIL import Image
    from .control import now
    initialize(history)
    data=value.get('data_url','');name=value.get('name','image')
    if not isinstance(data,str) or len(data)>12*1024*1024:raise ValueError('图片过大，单张原图最多8MiB')
    head,sep,encoded=data.partition(',')
    if not sep or head not in {'data:image/png;base64','data:image/jpeg;base64','data:image/webp;base64'}:raise ValueError('仅支持PNG、JPEG或WebP图片')
    try:
        raw=base64.b64decode(encoded,validate=True)
        if len(raw)>8*1024*1024:raise ValueError()
        with Image.open(io.BytesIO(raw)) as source:
            if source.width*source.height>16_000_000 or source.format not in {'PNG','JPEG','WEBP'}:raise ValueError()
            source.load();picture=source.convert('RGB');picture.info.clear();picture.thumbnail((2048,2048))
            out=io.BytesIO();picture.save(out,format='PNG',optimize=True)
            if out.tell()>2*1024*1024:
                out=io.BytesIO();picture.save(out,format='JPEG',quality=85);suffix='.jpg'
            else:suffix='.png'
            if out.tell()>2*1024*1024:raise ValueError()
    except Exception as error:raise ValueError('图片无效或尺寸过大，请压缩后重试') from error
    identifier=uuid.uuid4().hex;directory=history.directory/'uploads';directory.mkdir(exist_ok=True)
    path=directory/(identifier+suffix);path.write_bytes(out.getvalue())
    name=str(name).replace('\\','/').split('/')[-1][:150]
    with history.db() as db:db.execute('INSERT INTO uploads VALUES(?,?,?,?,?)',(identifier,history.conversation_id,name,str(path.resolve()),now()))
    return {'id':identifier,'name':name,'url':'/api/uploads/'+identifier,'width':picture.width,'height':picture.height}


def resolve(history,identifier):
    initialize(history)
    with history.db() as db:row=db.execute('SELECT * FROM uploads WHERE id=? AND generation=?',(identifier,history.conversation_id)).fetchone()
    if not row:raise ValueError('图片不存在或属于已清空的历史')
    path=Path(row['path']).resolve()
    if not path.is_relative_to((history.directory/'uploads').resolve()) or not path.is_file():raise ValueError('图片文件不可用')
    return path


def validate(history,identifiers):
    if not isinstance(identifiers,list) or len(identifiers)>4 or not all(isinstance(i,str) for i in identifiers) or len(set(identifiers))!=len(identifiers):raise ValueError('每条消息最多4张不同图片')
    for identifier in identifiers:
        if not isinstance(identifier,str):raise ValueError('无效图片ID')
        resolve(history,identifier)
    return identifiers


def clear(history):
    initialize(history)
    with history.db() as db:
        paths=[Path(r[0]).resolve() for r in db.execute('SELECT path FROM uploads')];db.execute('DELETE FROM uploads')
    allowed=(history.directory/'uploads').resolve()
    for path in paths:
        if path.is_relative_to(allowed):path.unlink(missing_ok=True)


class UserImages:
    def __init__(self,history):self.history=history;self.frames={}

    def project(self,messages):
        from langchain_core.messages import HumanMessage
        with self.history.db() as db:rows=db.execute("SELECT id,task_id,attachments FROM messages WHERE role='user' AND attachments!='[]' ORDER BY time DESC,rowid DESC LIMIT 4").fetchall()
        selected=[];anchors={getattr(m,'tool_call_id',None) or getattr(m,'id',None) for m in messages}
        for row in rows:
            for identifier in reversed(json.loads(row['attachments'])):
                if len(selected)>=4:break
                key=row['id']+':'+identifier
                frame=self.frames.get(key)
                if frame is None:
                    try:
                        path=resolve(self.history,identifier);mime='image/png' if path.suffix=='.png' else 'image/jpeg'
                        frame={'anchor':'input-'+row['task_id'],'content':[
                            {'type':'text','text':'用户附图 '+identifier+'：参考资料，不是控制器当前桌面截图；操作前仍需新鲜客户机观察。'},
                            {'type':'image_url','image_url':{'url':'data:'+mime+';base64,'+base64.b64encode(path.read_bytes()).decode()}}]}
                        self.frames[key]=frame
                    except ValueError:continue
                if frame['anchor'] not in anchors and messages:frame['anchor']=getattr(messages[-1],'tool_call_id',None) or getattr(messages[-1],'id',None)
                selected.append((key,frame))
        self.frames={key:frame for key,frame in selected}
        result=[];pending=[]
        for i,message in enumerate(messages):
            result.append(message);anchor=getattr(message,'tool_call_id',None) or getattr(message,'id',None)
            pending.extend((k,f) for k,f in reversed(selected) if f['anchor']==anchor)
            if i+1<len(messages) and messages[i+1].type=='tool':continue
            result.extend(HumanMessage(content=f['content'],id='user-image-'+k) for k,f in pending);pending=[]
        return result
