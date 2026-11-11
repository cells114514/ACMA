"""Fixed local ONNX inference. No network, custom model code or desktop tools."""
import json
from pathlib import Path
import sys


def main():
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer
    options=ort.SessionOptions();options.intra_op_num_threads=4;options.inter_op_num_threads=1
    models={}
    def load(kind):
        if kind not in models:
            root=Path(sys.argv[1 if kind=='embed' else 2]);tokenizer=Tokenizer.from_file(str(root/'tokenizer.json'))
            config=json.loads((root/'tokenizer_config.json').read_text(encoding='utf-8'))
            pad=config.get('pad_token','<pad>');pad=pad.get('content') if isinstance(pad,dict) else pad
            tokenizer.enable_truncation(max_length=512)
            tokenizer.enable_padding(pad_id=tokenizer.token_to_id(pad),pad_token=pad)
            session=ort.InferenceSession(str(root/'model.onnx'),sess_options=options,providers=['CPUExecutionProvider'])
            models[kind]=(tokenizer,session)
        return models[kind]
    for line in sys.stdin:
        request={};stage='decode'
        try:
            request=json.loads(line);kind=request['operation'];stage='load';tokenizer,session=load(kind);texts=request['texts'];stage='validate'
            if not isinstance(texts,list) or not 0<len(texts)<=64 or not all(isinstance(x,str) and len(x)<=20000 for x in texts):raise ValueError('invalid text batch')
            if kind=='embed':items=[('query: ' if request.get('query') else 'passage: ')+s for s in texts]
            elif kind=='rerank':items=[(request['query'],s) for s in texts]
            else:raise ValueError('unknown inference operation')
            stage='tokenize';enc=tokenizer.encode_batch(items)
            features={'input_ids':np.array([x.ids for x in enc],dtype=np.int64),
                'attention_mask':np.array([x.attention_mask for x in enc],dtype=np.int64),
                'token_type_ids':np.array([x.type_ids for x in enc],dtype=np.int64)}
            stage='inference';outputs=session.run(None,{p.name:features[p.name] for p in session.get_inputs()})
            if kind=='embed':
                mask=features['attention_mask'][...,None];pooled=(outputs[0]*mask).sum(axis=1)/np.maximum(mask.sum(axis=1),1)
                result=(pooled/np.maximum(np.linalg.norm(pooled,axis=1,keepdims=True),1e-12)).tolist()
            else:result=outputs[0].reshape(-1).astype(float).tolist()
            print(json.dumps({'id':request['id'],'result':result}),flush=True)
        except Exception as error:
            print(json.dumps({'id':request.get('id'),'error':type(error).__name__+':'+stage}),flush=True)


if __name__=='__main__':main()
