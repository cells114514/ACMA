import {createElement} from 'react';
import Markdown, {type Components} from 'react-markdown';
import remarkGfm from 'remark-gfm';

const components:Components={
 a:({node,children,...props})=>createElement('a',{...props,target:'_blank',rel:'noopener noreferrer'},children),
 table:({node,children,...props})=>createElement('div',{className:'message-table'},createElement('table',props,children)),
 img:({node,src,alt})=>typeof src==='string'&&/^\/api\/(?:artifacts|uploads)\/[a-f0-9]{32}$/.test(src)
  ?createElement('a',{href:src,target:'_blank',rel:'noopener noreferrer'},createElement('img',{src,alt:alt||'截图',loading:'lazy'}))
  :createElement('span',{className:'message-image-label'},alt?`[图片：${alt}]`:'[图片]'),
};

/** Message text is Markdown data, never executable HTML. Attachments stay separate. */
export function MessageBody({text}:{text:string}){
 return createElement('div',{className:'message-markdown'},
  createElement(Markdown,{remarkPlugins:[remarkGfm],skipHtml:true,components,children:text}));
}
