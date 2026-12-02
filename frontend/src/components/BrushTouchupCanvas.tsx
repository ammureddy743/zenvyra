"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  Eraser,
  Hand,
  PaintBucket,
  Redo2,
  RotateCcw,
  Undo2,
  ZoomIn,
  ZoomOut,
} from "lucide-react";

interface BrushTouchupCanvasProps {
  originalSrc: string;
  resultSrc: string;
  onUpdatedResult: (newDataUrl: string) => void;
}

export function BrushTouchupCanvas({
  originalSrc,
  resultSrc,
  onUpdatedResult,
}: BrushTouchupCanvasProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const originalCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const stampCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const historyRef = useRef<ImageData[]>([]);
  const historyIndexRef = useRef<number>(-1);
  const isDrawingRef = useRef(false);
  const lastPosRef = useRef<{ x: number; y: number } | null>(null);
  const panStartRef = useRef({ x: 0, y: 0, panX: 0, panY: 0 });
  const isPanningRef = useRef(false);

  const [mode, setMode] = useState<"erase" | "restore" | "pan">("erase");
  const [brushSize, setBrushSize] = useState(28);
  const [softness, setSoftness] = useState(35);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [canUndo, setCanUndo] = useState(false);
  const [canRedo, setCanRedo] = useState(false);

  const syncHistoryFlags = () => {
    setCanUndo(historyIndexRef.current > 0);
    setCanRedo(historyIndexRef.current < historyRef.current.length - 1);
  };

  useEffect(() => {
    let cancelled = false;
    const origImg = new Image();
    const resImg = new Image();
    origImg.crossOrigin = "anonymous";
    resImg.crossOrigin = "anonymous";

    Promise.all([
      new Promise<void>((resolve) => {
        origImg.onload = () => resolve();
        origImg.src = originalSrc;
      }),
      new Promise<void>((resolve) => {
        resImg.onload = () => resolve();
        resImg.src = resultSrc;
      }),
    ]).then(() => {
      if (cancelled) return;
      const canvas = canvasRef.current;
      if (!canvas) return;
      canvas.width = resImg.naturalWidth;
      canvas.height = resImg.naturalHeight;

      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(resImg, 0, 0);

      // Keep offscreen full-res original for Restore brush
      const origCanvas = document.createElement("canvas");
      origCanvas.width = resImg.naturalWidth;
      origCanvas.height = resImg.naturalHeight;
      const origCtx = origCanvas.getContext("2d");
      origCtx?.drawImage(origImg, 0, 0, resImg.naturalWidth, resImg.naturalHeight);
      originalCanvasRef.current = origCanvas;

      const initialSnapshot = ctx.getImageData(0, 0, canvas.width, canvas.height);
      historyRef.current = [initialSnapshot];
      historyIndexRef.current = 0;
      syncHistoryFlags();
    });

    return () => {
      cancelled = true;
    };
  }, [originalSrc, resultSrc]);

  const getCanvasPoint = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current!;
    const rect = canvas.getBoundingClientRect();
    const scaleX = canvas.width / rect.width;
    const scaleY = canvas.height / rect.height;
    return {
      x: (e.clientX - rect.left) * scaleX,
      y: (e.clientY - rect.top) * scaleY,
      scaledRadius: (brushSize / 2) * ((scaleX + scaleY) / 2),
    };
  };

  const paintStroke = useCallback(
    (
      from: { x: number; y: number },
      to: { x: number; y: number },
      radius: number
    ) => {
      const canvas = canvasRef.current;
      const ctx = canvas?.getContext("2d");
      if (!canvas || !ctx || mode === "pan") return;

      const steps = Math.max(
        1,
        Math.ceil(Math.hypot(to.x - from.x, to.y - from.y) / Math.max(2, radius * 0.25))
      );
      const innerStop = Math.max(0, Math.min(0.99, 1 - softness / 100));

      for (let i = 0; i <= steps; i++) {
        const t = i / steps;
        const x = from.x + (to.x - from.x) * t;
        const y = from.y + (to.y - from.y) * t;

        if (mode === "erase") {
          ctx.save();
          ctx.globalCompositeOperation = "destination-out";
          if (softness <= 0) {
            ctx.beginPath();
            ctx.arc(x, y, radius, 0, Math.PI * 2);
            ctx.fillStyle = "rgba(0,0,0,1)";
            ctx.fill();
          } else {
            const grad = ctx.createRadialGradient(x, y, radius * innerStop, x, y, radius);
            grad.addColorStop(0, "rgba(0,0,0,1)");
            grad.addColorStop(1, "rgba(0,0,0,0)");
            ctx.beginPath();
            ctx.arc(x, y, radius, 0, Math.PI * 2);
            ctx.fillStyle = grad;
            ctx.fill();
          }
          ctx.restore();
        } else if (originalCanvasRef.current) {
          if (softness <= 0) {
            ctx.save();
            ctx.beginPath();
            ctx.arc(x, y, radius, 0, Math.PI * 2);
            ctx.clip();
            ctx.drawImage(originalCanvasRef.current, 0, 0);
            ctx.restore();
          } else {
            const dim = Math.max(2, Math.ceil(radius * 2 + 2));
            let stamp = stampCanvasRef.current;
            if (!stamp) {
              stamp = document.createElement("canvas");
              stampCanvasRef.current = stamp;
            }
            if (stamp.width !== dim || stamp.height !== dim) {
              stamp.width = dim;
              stamp.height = dim;
            }
            const sctx = stamp.getContext("2d");
            if (!sctx) continue;
            sctx.clearRect(0, 0, dim, dim);
            const half = dim / 2;
            const srcX = x - half;
            const srcY = y - half;
            sctx.globalCompositeOperation = "source-over";
            sctx.drawImage(
              originalCanvasRef.current,
              srcX,
              srcY,
              dim,
              dim,
              0,
              0,
              dim,
              dim
            );
            sctx.globalCompositeOperation = "destination-in";
            const grad = sctx.createRadialGradient(
              half,
              half,
              radius * innerStop,
              half,
              half,
              radius
            );
            grad.addColorStop(0, "rgba(0,0,0,1)");
            grad.addColorStop(1, "rgba(0,0,0,0)");
            sctx.fillStyle = grad;
            sctx.fillRect(0, 0, dim, dim);
            ctx.drawImage(stamp, srcX, srcY);
          }
        }
      }
    },
    [mode, softness]
  );

  const commitHistory = () => {
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx) return;

    const snapshot = ctx.getImageData(0, 0, canvas.width, canvas.height);
    const nextHistory = historyRef.current.slice(0, historyIndexRef.current + 1);
    nextHistory.push(snapshot);
    if (nextHistory.length > 25) nextHistory.shift();
    historyRef.current = nextHistory;
    historyIndexRef.current = nextHistory.length - 1;
    syncHistoryFlags();
    onUpdatedResult(canvas.toDataURL("image/png"));
  };

  const handleUndo = useCallback(() => {
    if (historyIndexRef.current <= 0) return;
    historyIndexRef.current -= 1;
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx) return;
    ctx.putImageData(historyRef.current[historyIndexRef.current], 0, 0);
    syncHistoryFlags();
    onUpdatedResult(canvas.toDataURL("image/png"));
  }, [onUpdatedResult]);

  const handleRedo = useCallback(() => {
    if (historyIndexRef.current >= historyRef.current.length - 1) return;
    historyIndexRef.current += 1;
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx) return;
    ctx.putImageData(historyRef.current[historyIndexRef.current], 0, 0);
    syncHistoryFlags();
    onUpdatedResult(canvas.toDataURL("image/png"));
  }, [onUpdatedResult]);

  const resetZoom = () => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
    if (mode === "pan") setMode("erase");
  };

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (
        e.target instanceof HTMLInputElement ||
        e.target instanceof HTMLTextAreaElement
      ) {
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") {
        e.preventDefault();
        if (e.shiftKey) handleRedo();
        else handleUndo();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "y") {
        e.preventDefault();
        handleRedo();
      } else if (e.key === "[") {
        setBrushSize((s) => Math.max(6, s - 4));
      } else if (e.key === "]") {
        setBrushSize((s) => Math.min(90, s + 4));
      } else if (e.key.toLowerCase() === "e") {
        setMode("erase");
      } else if (e.key.toLowerCase() === "r") {
        setMode("restore");
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [handleUndo, handleRedo]);

  return (
    <div className="space-y-3">
      {/* Brush & Zoom Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 px-3 py-2 text-xs">
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => setMode("erase")}
            title="Erase background (E)"
            className={`flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 font-medium transition-colors ${
              mode === "erase"
                ? "bg-rose-600 text-white"
                : "bg-zinc-100 dark:bg-zinc-800 text-zinc-700 dark:text-zinc-300"
            }`}
          >
            <Eraser className="h-3.5 w-3.5" />
            Erase
          </button>
          <button
            type="button"
            onClick={() => setMode("restore")}
            title="Restore subject (R)"
            className={`flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 font-medium transition-colors ${
              mode === "restore"
                ? "bg-emerald-600 text-white"
                : "bg-zinc-100 dark:bg-zinc-800 text-zinc-700 dark:text-zinc-300"
            }`}
          >
            <PaintBucket className="h-3.5 w-3.5" />
            Restore
          </button>
          <button
            type="button"
            onClick={() => setMode("pan")}
            disabled={zoom <= 1}
            title="Pan zoomed image"
            className={`flex items-center gap-1 rounded-lg px-2 py-1.5 font-medium transition-colors disabled:opacity-40 ${
              mode === "pan"
                ? "bg-violet-600 text-white"
                : "bg-zinc-100 dark:bg-zinc-800 text-zinc-700 dark:text-zinc-300"
            }`}
          >
            <Hand className="h-3.5 w-3.5" />
            Pan
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <div className="flex items-center gap-1.5 min-w-[115px]">
            <span className="text-zinc-500 dark:text-zinc-400">Size</span>
            <input
              type="range"
              min={6}
              max={90}
              value={brushSize}
              onChange={(e) => setBrushSize(Number(e.target.value))}
              className="w-20 accent-violet-600"
            />
            <span className="w-8 shrink-0 font-mono text-right">{brushSize}px</span>
          </div>

          <div className="flex items-center gap-1.5 min-w-[115px]">
            <span className="text-zinc-500 dark:text-zinc-400">Soft</span>
            <input
              type="range"
              min={0}
              max={100}
              step={5}
              value={softness}
              onChange={(e) => setSoftness(Number(e.target.value))}
              className="w-16 accent-violet-600"
            />
            <span className="w-8 shrink-0 font-mono text-right">{softness}%</span>
          </div>
        </div>

        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => {
              const next = Math.max(1, +(zoom - 0.5).toFixed(1));
              setZoom(next);
              if (next === 1) {
                setPan({ x: 0, y: 0 });
                if (mode === "pan") setMode("erase");
              }
            }}
            disabled={zoom <= 1}
            className="rounded-lg p-1.5 hover:bg-zinc-100 dark:hover:bg-zinc-800 disabled:opacity-40"
            title="Zoom out"
          >
            <ZoomOut className="h-3.5 w-3.5" />
          </button>
          <span className="min-w-[2.8rem] text-center font-mono font-medium">
            {Math.round(zoom * 100)}%
          </span>
          <button
            type="button"
            onClick={() => setZoom((z) => Math.min(4, +(z + 0.5).toFixed(1)))}
            disabled={zoom >= 4}
            className="rounded-lg p-1.5 hover:bg-zinc-100 dark:hover:bg-zinc-800 disabled:opacity-40"
            title="Zoom in"
          >
            <ZoomIn className="h-3.5 w-3.5" />
          </button>
          {zoom > 1 && (
            <button
              type="button"
              onClick={resetZoom}
              className="rounded-lg border border-zinc-200 dark:border-zinc-700 p-1 hover:bg-zinc-100 dark:hover:bg-zinc-800"
              title="Reset zoom"
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </button>
          )}
          <span className="mx-1 h-4 w-px bg-zinc-200 dark:bg-zinc-700" />
          <button
            type="button"
            onClick={handleUndo}
            disabled={!canUndo}
            className="flex items-center gap-1 rounded-lg border border-zinc-200 dark:border-zinc-700 px-2 py-1 hover:bg-zinc-100 dark:hover:bg-zinc-800 disabled:opacity-40"
            title="Undo (Ctrl+Z)"
          >
            <Undo2 className="h-3.5 w-3.5" />
            Undo
          </button>
          <button
            type="button"
            onClick={handleRedo}
            disabled={!canRedo}
            className="flex items-center gap-1 rounded-lg border border-zinc-200 dark:border-zinc-700 px-2 py-1 hover:bg-zinc-100 dark:hover:bg-zinc-800 disabled:opacity-40"
            title="Redo (Ctrl+Shift+Z)"
          >
            <Redo2 className="h-3.5 w-3.5" />
            Redo
          </button>
        </div>
      </div>

      {/* Canvas */}
      <div className="relative aspect-[4/3] w-full overflow-hidden rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-checkerboard flex items-center justify-center">
        <div
          className="flex h-full w-full items-center justify-center"
          style={{
            transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
            transformOrigin: "center center",
            transition: isPanningRef.current ? "none" : "transform 0.12s ease-out",
          }}
        >
          <canvas
            ref={canvasRef}
            onPointerDown={(e) => {
              (e.currentTarget as HTMLCanvasElement).setPointerCapture(e.pointerId);
              if (mode === "pan" && zoom > 1) {
                isPanningRef.current = true;
                panStartRef.current = {
                  x: e.clientX,
                  y: e.clientY,
                  panX: pan.x,
                  panY: pan.y,
                };
                return;
              }
              isDrawingRef.current = true;
              const pt = getCanvasPoint(e);
              lastPosRef.current = { x: pt.x, y: pt.y };
              paintStroke(lastPosRef.current, lastPosRef.current, pt.scaledRadius);
            }}
            onPointerMove={(e) => {
              if (isPanningRef.current) {
                setPan({
                  x: panStartRef.current.panX + (e.clientX - panStartRef.current.x),
                  y: panStartRef.current.panY + (e.clientY - panStartRef.current.y),
                });
                return;
              }
              if (!isDrawingRef.current || !lastPosRef.current) return;
              const pt = getCanvasPoint(e);
              paintStroke(lastPosRef.current, { x: pt.x, y: pt.y }, pt.scaledRadius);
              lastPosRef.current = { x: pt.x, y: pt.y };
            }}
            onPointerUp={() => {
              if (isPanningRef.current) {
                isPanningRef.current = false;
                return;
              }
              if (!isDrawingRef.current) return;
              isDrawingRef.current = false;
              lastPosRef.current = null;
              commitHistory();
            }}
            onPointerCancel={() => {
              isPanningRef.current = false;
              isDrawingRef.current = false;
              lastPosRef.current = null;
            }}
            className={`max-h-full max-w-full touch-none object-contain ${
              mode === "pan" ? "cursor-grab active:cursor-grabbing" : "cursor-crosshair"
            }`}
          />
        </div>
      </div>
      <p className="text-[11px] text-zinc-500 dark:text-zinc-400">
        Tip: Use <span className="font-mono">[</span> / <span className="font-mono">]</span> for brush size, <span className="font-mono">E</span> Erase, <span className="font-mono">R</span> Restore, <span className="font-mono">Ctrl+Z</span> Undo.
      </p>
    </div>
  );
}
