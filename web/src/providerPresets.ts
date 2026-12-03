export type PresetModel={id:string,name:string,vision:boolean,context_tokens:number};
export type ProviderPreset={id:string,name:string,base_url:string,model:string,reasoning:string,vision:boolean,local:boolean,models?:PresetModel[]};

export function findPresetModel(preset:ProviderPreset|undefined,modelId:string){
 return preset?.models?.find(model=>model.id===modelId);
}

// Model IDs stay editable. Official metadata is applied only on an exact ID
// match. A catalogued preset's unknown ID falls back to unverified/conservative
// capabilities (no image input, 128k context, no thinking parameters) instead
// of inheriting the previous known model's 1M window or image support.
export const UNKNOWN_MODEL_CONTEXT=128000;
export const UNKNOWN_MODEL_MAX_TOKENS=8192;
export function applyPresetModel<T extends {model:string,vision:boolean,context_tokens:number,max_tokens:number,reasoning:string}>(draft:T,preset:ProviderPreset|undefined,modelId:string):T{
 const model=findPresetModel(preset,modelId);
 if(model)return {...draft,model:model.id,vision:model.vision,context_tokens:model.context_tokens,reasoning:draft.model!==modelId?'none':draft.reasoning};
 if(preset?.models)return {...draft,model:modelId,vision:false,context_tokens:UNKNOWN_MODEL_CONTEXT,
  max_tokens:Math.min(draft.max_tokens,UNKNOWN_MODEL_MAX_TOKENS),reasoning:'none'};
 return {...draft,model:modelId};
}
