import React, {useLayoutEffect,useRef,type ReactNode} from 'react';
import {usePointerDrag} from './workbenchResize';

export function TaskListScroll({children}:{children:ReactNode}) {
  const scroller=useRef<HTMLElement>(null);
  const items=useRef<HTMLDivElement>(null);
  const thumb=useRef<HTMLDivElement>(null);
  const drag=usePointerDrag<HTMLDivElement>();

  useLayoutEffect(()=>{
    const viewport=scroller.current, content=items.current, handle=thumb.current;
    if(!viewport||!content||!handle)return;
    function update(){
      if(!viewport||!handle)return;
      const height=viewport.clientHeight;
      const scrollRange=viewport.scrollHeight-height;
      handle.hidden=height<=0||scrollRange<=0;
      if(handle.hidden)return;
      const size=Math.min(height,Math.max(24,height*height/viewport.scrollHeight));
      handle.style.height=size+'px';
      handle.style.transform='translateY('+viewport.scrollTop*(height-size)/scrollRange+'px)';
    }
    const observer=new ResizeObserver(update);
    observer.observe(viewport);
    observer.observe(content);
    viewport.addEventListener('scroll',update,{passive:true});
    update();
    return ()=>{
      observer.disconnect();
      viewport.removeEventListener('scroll',update);
    };
  },[]);

  return <div className="task-list-frame">
    <nav ref={scroller} className="task-list" aria-label="选择查看任务" tabIndex={0}>
      <div ref={items} className="task-list-items">{children}</div>
    </nav>
    <div ref={thumb} className="task-scroll-thumb" hidden aria-hidden="true" {...drag.handlers}
      onPointerDown={event=>{
        const viewport=scroller.current;
        if(!viewport)return;
        const travel=viewport.clientHeight-event.currentTarget.getBoundingClientRect().height;
        if(travel<=0)return;
        const start=viewport.scrollTop;
        const scale=(viewport.scrollHeight-viewport.clientHeight)/travel;
        event.preventDefault();
        drag.begin(event,(_dx,dy)=>{viewport.scrollTop=start+dy*scale;});
      }}/>
  </div>;
}
