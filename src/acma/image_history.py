"""Cache-stable screenshot slots; old images change only at interval rollovers.

This is request projection, not an edit to checkpoints, receipts or artifacts.
"""
import copy


class ImageHistory:
    def __init__(self,keep=3,interval=8):
        if not 1<=keep<=8 or not 2<=interval<=16:raise ValueError('Invalid image retention policy')
        self.keep,self.interval=keep,interval
        self.frames=[];self.by_id={};self.cutoff=0;self.scope=None

    def reset_scope(self,scope):
        if self.scope!=scope:
            self.frames=[];self.by_id={};self.cutoff=0;self.scope=scope

    def add(self,identifier,metadata,block,anchor=None,force_new=False):
        previous=self.by_id.get(identifier)
        if previous is not None and previous['block'] is not None and not force_new:return previous
        occurrence=identifier if previous is None else identifier+':revisit-'+str(len(self.frames))
        frame={'id':occurrence,'metadata':copy.deepcopy(metadata),'block':copy.deepcopy(block),'anchor':anchor}
        self.by_id[identifier]=frame;self.frames.append(frame)
        new_cutoff=max(0,((len(self.frames)-self.keep)//self.interval)*self.interval)
        for i in range(self.cutoff,new_cutoff):self.frames[i]['block']=None
        self.cutoff=new_cutoff
        return frame

    def metadata(self):
        return [{'frame_id':f['id'],'retained':f['block'] is not None,**f['metadata']} for f in self.frames]

    def blocks(self):
        return [copy.deepcopy(f['block']) for f in self.frames if f['block'] is not None]

    def content_blocks(self):
        import json
        result=[]
        for frame in self.frames:
            result.append({'type':'text','text':json.dumps({'historical_screenshot':frame['metadata'],
                'retained':frame['block'] is not None,'authority':'captured evidence, not a live view'},ensure_ascii=False)})
            if frame['block'] is not None:result.append(copy.deepcopy(frame['block']))
        return result

    def project(self,messages):
        """Attach each frame at its original tool-result slot, not a moving tail."""
        result=[]
        anchors={}
        for f in self.frames:
            if f['anchor'] is not None:anchors.setdefault(f['anchor'],[]).append(f)
        pending=[]
        for index,message in enumerate(messages):
            anchor=getattr(message,'tool_call_id',None) or getattr(message,'id',None)
            frames=anchors.get(anchor)
            result.append(message)
            if frames:pending.extend(frames)
            # DeepSeek/Qwen accept images as user content. Never alter tool-result
            # JSON or insert a user message between sibling tool responses.
            if index+1<len(messages) and getattr(messages[index+1],'type',None)=='tool':continue
            if not pending:continue
            content=[]
            for f in pending:
                import json
                content.append({'type':'text','text':json.dumps({'historical_screenshot':f['metadata'],'retained':f['block'] is not None,
                    'instruction':'Captured evidence, not a live desktop. Old image removed at interval rollover.' if f['block'] is None else 'Captured evidence; use original capture freshness checks for actions.'},ensure_ascii=False)})
                if f['block'] is not None:content.append(copy.deepcopy(f['block']))
            from langchain_core.messages import HumanMessage
            result.append(HumanMessage(content=content,id='visual-evidence-'+'-'.join(f['id'] for f in pending)))
            pending=[]
        return result
