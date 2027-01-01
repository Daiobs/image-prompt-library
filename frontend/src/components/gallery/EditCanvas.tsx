import { useLayoutEffect, useRef, useState, type PointerEvent } from 'react';
import { Brush, Eraser, Hand, Minus, Plus, Redo2, Trash2, Undo2, ChevronsLeftRight } from 'lucide-react';
import { brushDiameter, fit, inside, moveCamera, pixelPoint, strokeEnd, type EditStroke, type Point } from '../../utils/editCanvas';
import './EditCanvas.css';

export type { EditStroke };
interface Props {
  src: string;
  width: number;
  height: number;
  strokes: EditStroke[];
  disabled: boolean;
  onChange: (strokes: EditStroke[]) => void;
  onDrawing: (active: boolean) => void;
}

function paint(canvas: HTMLCanvasElement, stroke: EditStroke, size: Point, start = 0) {
  const context = canvas.getContext('2d')!;
  context.setTransform(canvas.width / size[0], 0, 0, canvas.height / size[1], 0, 0);
  context.globalCompositeOperation = stroke.action === 'paint' ? 'source-over' : 'destination-out';
  context.fillStyle = context.strokeStyle = '#2877ff';
  context.lineWidth = brushDiameter(stroke.radius, ...size);
  context.lineCap = context.lineJoin = 'round';
  const [x, y] = pixelPoint(stroke.points[start], ...size);
  context.beginPath();
  if (stroke.points.length === 1) {
    context.arc(x, y, context.lineWidth / 2, 0, 2 * Math.PI);
    context.fill();
  } else {
    context.moveTo(x, y);
    for (let i = start + 1; i < stroke.points.length; i++) context.lineTo(...pixelPoint(stroke.points[i], ...size));
    context.stroke();
  }
}

const center: Point = [0, 0];
const tools = [['paint', '画笔', Brush], ['erase', '橡皮擦', Eraser], ['hand', '平移', Hand]] as const;

export default function EditCanvas({ src, width, height, strokes, disabled, onChange, onDrawing }: Props) {
  const viewport = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const cursor = useRef<HTMLDivElement>(null);
  const pointers = useRef(new Map<number, Point>());
  const pending = useRef<EditStroke | null>(null);
  const undo = useRef<EditStroke[][]>([]);
  const redo = useRef<EditStroke[][]>([]);
  const [tool, setTool] = useState<EditStroke['action'] | 'hand'>('paint');
  const [radius, setRadius] = useState(.035);
  const [camera, setCamera] = useState(fit);
  const [view, setView] = useState<Point>([1, 1]);
  const [notice, setNotice] = useState('');
  const [drawing, setDrawing] = useState(false);
  const size: Point = [width, height];
  const scale = Math.min(view[0] / width, view[1] / height);
  const frame: Point = [width * scale, height * scale];
  const diameter = brushDiameter(radius, ...size);
  const total = strokes.reduce((sum, stroke) => sum + stroke.points.length, 0);
  const locked = disabled || drawing;
  const overlay = Math.min(1, 8192 / Math.max(width, height));

  function redraw() {
    const mask = canvas.current!;
    const context = mask.getContext('2d')!;
    context.resetTransform();
    context.clearRect(0, 0, mask.width, mask.height);
    for (const stroke of strokes) paint(mask, stroke, size);
  }
  useLayoutEffect(redraw, [strokes, width, height]);
  useLayoutEffect(() => {
    // A resize changes the pixel transform under a captured pointer.
    pointers.current.clear();
    cursor.current!.hidden = true;
    finish(false);
  }, [view]);
  useLayoutEffect(() => {
    const observer = new ResizeObserver(([{ contentRect }]) => {
      setView([contentRect.width, contentRect.height]);
      setCamera(fit);
    });
    observer.observe(viewport.current!);
    return () => observer.disconnect();
  }, []);
  function change(next: EditStroke[]) {
    undo.current.push(strokes);
    if (undo.current.length > 128) undo.current.shift();
    redo.current.length = 0;
    setNotice('');
    onChange(next);
  }
  function travel(forward = false) {
    const next = (forward ? redo : undo).current.pop();
    if (!next) return;
    (forward ? undo : redo).current.push(strokes);
    setNotice('');
    onChange(next);
  }
  function zoom(factor: number, from = center, to = from) {
    setCamera(previous => moveCamera(previous, factor, from, to, frame, view));
    cursor.current!.hidden = true;
  }
  function coordinates(event: PointerEvent): Point {
    const bounds = viewport.current!.getBoundingClientRect();
    return [event.clientX - bounds.left - bounds.width / 2, event.clientY - bounds.top - bounds.height / 2];
  }
  function sample(event: PointerEvent): Point {
    const box = canvas.current!.getBoundingClientRect();
    return [(event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height];
  }
  function finish(commit: boolean) {
    const stroke = pending.current;
    if (!stroke) return;
    pending.current = null;
    setDrawing(false);
    onDrawing(false);
    if (commit) change([...strokes, stroke]);
    else redraw();
  }
  function down(e: PointerEvent<HTMLDivElement>) {
    if (disabled || e.button !== 0) return;
    viewport.current!.focus({ preventScroll: true });
    e.currentTarget.setPointerCapture(e.pointerId);
    pointers.current.set(e.pointerId, coordinates(e));
    if (pointers.current.size > 1) {
      finish(false);
      cursor.current!.hidden = true;
      return;
    }
    const point = sample(e);
    if (tool === 'hand' || !inside(point)) return;
    if (strokes.length >= 128 || total >= 8192) return setNotice('已达选区上限，请撤销部分笔画或清空后重绘。');
    setNotice('');
    setDrawing(true);
    onDrawing(true);
    pending.current = { action: tool, radius, points: [point] };
    paint(canvas.current!, pending.current, size);
  }
  function extend(point: Point) {
    const stroke = pending.current;
    if (!stroke) return;
    const points = stroke.points;
    const last = points[points.length - 1];
    const next = inside(point) ? point : strokeEnd(last, point);
    const [x, y] = pixelPoint(next, ...size);
    const [lx, ly] = pixelPoint(last, ...size);
    if (x !== lx || y !== ly) {
      if (points.length >= 2048 || total + points.length >= 8192) {
        finish(true);
        setNotice('已达笔画长度上限，请检查选区后再继续。');
        return;
      }
      points.push(next);
      paint(canvas.current!, stroke, size, points.length - 2);
    }
    if (!inside(point)) finish(true);
  }
  function move(e: PointerEvent<HTMLDivElement>) {
    const at = coordinates(e);
    const tracked = pointers.current;
    const before = tracked.get(e.pointerId);
    if (before) {
      tracked.set(e.pointerId, at);
      if (!pending.current) {
        if (tracked.size === 1 && tool === 'hand') zoom(1, before, at);
        if (tracked.size === 2) {
          const other = [...tracked.values()].find(p => p !== at)!;
          const distance = ([x, y]: Point) => Math.max(1, Math.hypot(x - other[0], y - other[1]));
          const middle = ([x, y]: Point): Point => [(x + other[0]) / 2, (y + other[1]) / 2];
          zoom(distance(at) / distance(before), middle(before), middle(at));
        }
        return;
      }
    }
    const point = sample(e);
    const ring = cursor.current!;
    ring.hidden = e.pointerType === 'touch' || tool === 'hand' || disabled || !inside(point);
    if (!ring.hidden) ring.style.transform = 'translate(-50%,-50%) translate(' + at[0] + 'px,' + at[1] + 'px)';
    if (before) extend(point);
  }
  function up(e: PointerEvent<HTMLDivElement>) {
    if (!pointers.current.delete(e.pointerId)) return;
    const commit = e.type === 'pointerup' && !disabled;
    if (commit && pending.current) extend(sample(e));
    finish(commit);
  }
  return <div className="pg-edit-canvas" onKeyDown={e => {
    if (locked || e.altKey) return;
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') {
      e.preventDefault(); travel(e.shiftKey);
    } else if (e.target === viewport.current) {
      if (e.key === '+' || e.key === '=') zoom(1.5);
      else if (e.key === '-') zoom(1 / 1.5);
      else if (e.key === '0') setCamera(fit);
      else if (e.key.startsWith('Arrow')) zoom(1, center, [e.key === 'ArrowLeft' ? 32 : e.key === 'ArrowRight' ? -32 : 0,
        e.key === 'ArrowUp' ? 32 : e.key === 'ArrowDown' ? -32 : 0]);
      else return;
      e.preventDefault();
    }
  }}>
    <div className="pg-edit-bar" role="group" aria-label="选区工具">
      {tools.map(([name, label, Icon]) => <button type="button" key={name} aria-label={label} title={label}
        aria-pressed={tool === name} disabled={locked} onClick={() => setTool(name)}><Icon size={17}/><span>{label}</span></button>)}
      <i/>
      <button type="button" title="撤销 (Ctrl+Z)" aria-label="撤销" disabled={locked || !undo.current.length} onClick={() => travel()}><Undo2 size={17}/></button>
      <button type="button" title="重做 (Ctrl+Shift+Z)" aria-label="重做" disabled={locked || !redo.current.length} onClick={() => travel(true)}><Redo2 size={17}/></button>
      <button type="button" title="清空选区" aria-label="清空选区" disabled={locked || !strokes.length} onClick={() => change([])}><Trash2 size={16}/></button>
    </div>
    <div className="pg-edit-view" ref={viewport} tabIndex={0} data-hand={tool === 'hand'} aria-label="绘制选区，使用加减键缩放、方向键平移" role="group"
      onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up} onLostPointerCapture={up}
      onPointerLeave={() => {cursor.current!.hidden = true;}}>
      <div className="pg-edit-frame" style={{width:frame[0],height:frame[1], transform:'translate(' + camera.x + 'px,' + camera.y + 'px) scale(' + camera.zoom + ')'}}>
        <img src={src} alt="待编辑原图" draggable={false}/>
        <canvas ref={canvas} width={Math.ceil(width*overlay)} height={Math.ceil(height*overlay)} data-testid="edit-mask" aria-label="局部编辑画布"/>
      </div>
      <div ref={cursor} hidden className="pg-edit-ring" style={{width:diameter*scale*camera.zoom}}/>
      {notice && <span className="pg-edit-notice" role="status">{notice}</span>}
    </div>
    <div className="pg-edit-bar pg-edit-controls">
      <label>笔刷<input aria-label="笔刷大小" type="range" min={1} max={200} value={Math.round(radius*1000)} disabled={locked}
        onChange={e => setRadius(+e.target.value / 1000)} /><output>{diameter} px</output></label>
      <i/>
      <button type="button" aria-label="缩小" disabled={locked || camera.zoom <= 1} onClick={() => zoom(1/1.5)}><Minus size={16}/></button>
      <button type="button" title="适应画布" aria-label="适应画布" disabled={locked} onClick={() => setCamera(fit)}>{Math.round(camera.zoom*100)}%</button>
      <button type="button" aria-label="放大" disabled={locked || camera.zoom >= 8} onClick={() => zoom(1.5)}><Plus size={16}/></button>
    </div>
  </div>;
}

export function EditCompare({ original, current }: { original: string; current: string }) {
  const [split, setSplit] = useState(50);
  const [failed, setFailed] = useState(false);
  if (failed) return <div role="alert">对比图片加载失败，请检查原图是否可用。</div>;
  return <div className="pg-edit-compare">
    <img src={original} alt="编辑前" onError={() => setFailed(true)}/>
    <div style={{clipPath:'inset(0 0 0 ' + split + '%)'}}><img src={current} alt="编辑后" onError={() => setFailed(true)}/></div>
    <span className="pg-edit-divider" style={{left:split+'%'}}><ChevronsLeftRight size={17}/></span>
    <span className="pg-edit-before">原图</span><span className="pg-edit-after">当前版本</span>
    <input type="range" aria-label="原图与当前版本对比" min={0} max={100} value={split} onChange={e => setSplit(+e.target.value)}/>
  </div>;
}
