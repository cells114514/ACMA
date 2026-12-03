import {useRef, type PointerEvent} from 'react';

export const clampSize = (size:number, min:number, max:number) =>
  Math.max(min, Math.min(max, size));

export function usePointerDrag<T extends HTMLElement>() {
  const session = useRef<{
    id:number;
    x:number;
    y:number;
    update:(dx:number,dy:number)=>void;
  }|null>(null);

  function begin(event:PointerEvent<T>, update:(dx:number,dy:number)=>void) {
    if (event.button !== 0) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    session.current = {id:event.pointerId,x:event.clientX,y:event.clientY,update};
  }

  function move(event:PointerEvent<T>) {
    const drag = session.current;
    if (!drag || drag.id !== event.pointerId) return;
    drag.update(event.clientX-drag.x,event.clientY-drag.y);
  }

  function finish(event:PointerEvent<T>) {
    if (session.current?.id === event.pointerId) session.current = null;
  }

  return {
    begin,
    handlers:{onPointerMove:move,onPointerUp:finish,onPointerCancel:finish,onLostPointerCapture:finish},
  };
}
