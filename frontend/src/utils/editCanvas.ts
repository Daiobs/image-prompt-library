export type Point = [number, number];
export type EditStroke = { action: 'paint' | 'erase'; radius: number; points: Point[] };
export type Camera = { x: number; y: number; zoom: number };
export const fit: Camera = { x: 0, y: 0, zoom: 1 };

// Pan offsets and gesture anchors are CSS pixels relative to the viewport centre.
export function moveCamera(camera: Camera, factor: number, from: Point, to: Point, frame: Point, viewport: Point): Camera {
  const zoom = Math.min(8, Math.max(1, camera.zoom * factor));
  if (zoom === 1) return fit;
  function axis(i: number, offset: number) {
    const limit = Math.max(0, (frame[i] * zoom - viewport[i]) / 2);
    if (!limit) return 0;
    return Math.max(-limit, Math.min(limit, to[i] - (from[i] - offset) * zoom / camera.zoom));
  }
  return { zoom, x: axis(0, camera.x), y: axis(1, camera.y) };
}

export function inside([x, y]: Point) {
  return x >= 0 && x <= 1 && y >= 0 && y <= 1;
}

// End a captured stroke at its first exit. Clamping all samples paints along
// the border; connecting a later re-entry would also select unpainted pixels.
export function strokeEnd([x, y]: Point, [u, v]: Point): Point {
  function cross(a: number, b: number) {
    return b < 0 ? a / (a - b) : b > 1 ? (1 - a) / (b - a) : 1;
  }
  const t = Math.min(cross(x, u), cross(y, v));
  const clamp = (n: number) => Math.max(0, Math.min(1, n));
  return [clamp(x + (u - x) * t), clamp(y + (v - y) * t)];
}

// Match the worker's integer centres and inclusive brush diameter. Display
// scaling never changes the original pixel grid or the recorded coordinates.
export function pixelPoint([x, y]: Point, width: number, height: number): Point {
  return [Math.round(x * (width - 1)) + .5, Math.round(y * (height - 1)) + .5];
}

export function brushDiameter(radius: number, width: number, height: number) {
  return 2 * Math.max(1, Math.round(radius * Math.min(width, height))) + 1;
}
