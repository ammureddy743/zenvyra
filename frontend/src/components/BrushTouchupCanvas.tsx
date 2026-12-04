"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Eraser,
  Hand,
  Loader2,
  MousePointerClick,
  PaintBucket,
  Redo2,
  RotateCcw,
  Undo2,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { API_BASE } from "@/lib/api";

interface BrushTouchupCanvasProps {
  originalSrc: string;
  originalFile?: File | null;
  resultSrc: string;
  onUpdatedResult: (newUrl: string) => void;
}

interface HistoryEntry {
  imageData: ImageData;
  alphaBlobUrl: string | null;
  resultBlobUrl: string | null;
}

function revokeEntryUrls(entry: HistoryEntry) {
  if (entry.alphaBlobUrl) URL.revokeObjectURL(entry.alphaBlobUrl);
  if (entry.resultBlobUrl) URL.revokeObjectURL(entry.resultBlobUrl);
}

export function BrushTouchupCanvas({
  originalSrc,
  originalFile = null,
  resultSrc,
  onUpdatedResult,
}: BrushTouchupCanvasProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const originalCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const origDimsRef = useRef<{ w: number; h: number }>({ w: 0, h: 0 });
  const stampCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const historyRef = useRef<HistoryEntry[]>([]);
  const historyIndexRef = useRef<number>(-1);
  const lastEmittedUrlRef = useRef<string | null>(null);
  const isDrawingRef = useRef(false);
  const lastPosRef = useRef<{ x: number; y: number } | null>(null);
  const clickStartRef = useRef<{
    clientX: number;
    clientY: number;
    canvasX: number;
    canvasY: number;
    origX: number;
    origY: number;
  } | null>(null);
  const panStartRef = useRef({ x: 0, y: 0, panX: 0, panY: 0 });
  const isPanningRef = useRef(false);

  const [mode, setMode] = useState<"erase" | "restore" | "click_remove" | "pan">("erase");
  const [brushSize, setBrushSize] = useState(28);
  const [softness, setSoftness] = useState(35);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [canUndo, setCanUndo] = useState(false);
  const [canRedo, setCanRedo] = useState(false);
  const [isClickRemoving, setIsClickRemoving] = useState(false);
  const [clickNotice, setClickNotice] = useState<string | null>(null);
  const [dragRectPreview, setDragRectPreview] = useState<{
    left: number;
    top: number;
    width: number;
    height: number;
  } | null>(null);

  const syncHistoryFlags = () => {
    setCanUndo(historyIndexRef.current > 0);
    setCanRedo(historyIndexRef.current < historyRef.current.length - 1);
  };

  useEffect(() => {
    if (resultSrc && resultSrc === lastEmittedUrlRef.current) {
      return;
    }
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
      origDimsRef.current = {
        w: origImg.naturalWidth || resImg.naturalWidth,
        h: origImg.naturalHeight || resImg.naturalHeight,
      };

      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(resImg, 0, 0);

      // Keep offscreen full-res original for Restore brush & Click Remove upload fallback
      const origCanvas = document.createElement("canvas");
      origCanvas.width = resImg.naturalWidth;
      origCanvas.height = resImg.naturalHeight;
      const origCtx = origCanvas.getContext("2d");
      origCtx?.drawImage(origImg, 0, 0, resImg.naturalWidth, resImg.naturalHeight);
      originalCanvasRef.current = origCanvas;

      historyRef.current.forEach(revokeEntryUrls);
      const initialSnapshot = ctx.getImageData(0, 0, canvas.width, canvas.height);
      historyRef.current = [
        { imageData: initialSnapshot, alphaBlobUrl: null, resultBlobUrl: null },
      ];
      historyIndexRef.current = 0;
      syncHistoryFlags();
      setClickNotice(null);
    });

    return () => {
      cancelled = true;
    };
  }, [originalSrc, resultSrc]);

  useEffect(() => {
    return () => {
      historyRef.current.forEach((entry) => {
        if (entry.alphaBlobUrl) URL.revokeObjectURL(entry.alphaBlobUrl);
        if (entry.resultBlobUrl && entry.resultBlobUrl !== lastEmittedUrlRef.current) {
          URL.revokeObjectURL(entry.resultBlobUrl);
        }
      });
    };
  }, []);

  const getCanvasPoint = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current!;
    const rect = canvas.getBoundingClientRect();
    const scaleX = canvas.width / rect.width;
    const scaleY = canvas.height / rect.height;
    const origW = origDimsRef.current.w || canvas.width;
    const origH = origDimsRef.current.h || canvas.height;
    return {
      x: (e.clientX - rect.left) * scaleX,
      y: (e.clientY - rect.top) * scaleY,
      origX: Math.max(0, Math.min(origW - 1, Math.round(((e.clientX - rect.left) / rect.width) * origW))),
      origY: Math.max(0, Math.min(origH - 1, Math.round(((e.clientY - rect.top) / rect.height) * origH))),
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

  const emitCanvasSnapshot = useCallback(
    async (alphaBlob?: Blob | null) => {
      const canvas = canvasRef.current;
      if (!canvas) return null;
      const blob = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob((b) => resolve(b), "image/png")
      );
      if (!blob) return null;
      const resultBlobUrl = URL.createObjectURL(blob);
      const alphaBlobUrl = alphaBlob ? URL.createObjectURL(alphaBlob) : null;
      lastEmittedUrlRef.current = resultBlobUrl;
      onUpdatedResult(resultBlobUrl);
      return { resultBlobUrl, alphaBlobUrl };
    },
    [onUpdatedResult]
  );

  const commitHistory = useCallback(
    async (alphaBlob?: Blob | null) => {
      const canvas = canvasRef.current;
      const ctx = canvas?.getContext("2d");
      if (!canvas || !ctx) return;

      const snapshot = ctx.getImageData(0, 0, canvas.width, canvas.height);
      const droppedRedo = historyRef.current.slice(historyIndexRef.current + 1);
      droppedRedo.forEach((entry) => {
        if (entry.alphaBlobUrl) URL.revokeObjectURL(entry.alphaBlobUrl);
        if (entry.resultBlobUrl && entry.resultBlobUrl !== lastEmittedUrlRef.current) {
          URL.revokeObjectURL(entry.resultBlobUrl);
        }
      });

      const urls = await emitCanvasSnapshot(alphaBlob);
      const nextHistory = historyRef.current.slice(0, historyIndexRef.current + 1);
      nextHistory.push({
        imageData: snapshot,
        alphaBlobUrl: urls?.alphaBlobUrl ?? null,
        resultBlobUrl: urls?.resultBlobUrl ?? null,
      });
      if (nextHistory.length > 25) {
        const evicted = nextHistory.shift();
        if (evicted) {
          if (evicted.alphaBlobUrl) URL.revokeObjectURL(evicted.alphaBlobUrl);
          if (evicted.resultBlobUrl && evicted.resultBlobUrl !== lastEmittedUrlRef.current) {
            URL.revokeObjectURL(evicted.resultBlobUrl);
          }
        }
      }
      historyRef.current = nextHistory;
      historyIndexRef.current = nextHistory.length - 1;
      syncHistoryFlags();
    },
    [emitCanvasSnapshot]
  );

  const handleUndo = useCallback(() => {
    if (historyIndexRef.current <= 0) return;
    historyIndexRef.current -= 1;
    const entry = historyRef.current[historyIndexRef.current];
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx || !entry) return;
    ctx.putImageData(entry.imageData, 0, 0);
    syncHistoryFlags();
    if (entry.resultBlobUrl) {
      lastEmittedUrlRef.current = entry.resultBlobUrl;
      onUpdatedResult(entry.resultBlobUrl);
    } else {
      void emitCanvasSnapshot().then((urls) => {
        if (urls) {
          entry.resultBlobUrl = urls.resultBlobUrl;
        }
      });
    }
  }, [emitCanvasSnapshot, onUpdatedResult]);

  const handleRedo = useCallback(() => {
    if (historyIndexRef.current >= historyRef.current.length - 1) return;
    historyIndexRef.current += 1;
    const entry = historyRef.current[historyIndexRef.current];
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx || !entry) return;
    ctx.putImageData(entry.imageData, 0, 0);
    syncHistoryFlags();
    if (entry.resultBlobUrl) {
      lastEmittedUrlRef.current = entry.resultBlobUrl;
      onUpdatedResult(entry.resultBlobUrl);
    } else {
      void emitCanvasSnapshot().then((urls) => {
        if (urls) {
          entry.resultBlobUrl = urls.resultBlobUrl;
        }
      });
    }
  }, [emitCanvasSnapshot, onUpdatedResult]);

  const runClickRemove = useCallback(
    async (selection: { x: number; y: number } | { rect: [number, number, number, number] }) => {
      const canvas = canvasRef.current;
      const ctx = canvas?.getContext("2d");
      if (!canvas || !ctx || isClickRemoving) return;

      setIsClickRemoving(true);
      setClickNotice(null);
      try {
        // Export current alpha channel as grayscale PNG (R=G=B=A, A=255)
        const currentData = ctx.getImageData(0, 0, canvas.width, canvas.height);
        const maskCanvas = document.createElement("canvas");
        maskCanvas.width = canvas.width;
        maskCanvas.height = canvas.height;
        const mctx = maskCanvas.getContext("2d");
        if (!mctx) return;
        const maskImgData = mctx.createImageData(canvas.width, canvas.height);
        const srcPx = currentData.data;
        const dstPx = maskImgData.data;
        for (let i = 0; i < srcPx.length; i += 4) {
          const a = srcPx[i + 3];
          dstPx[i] = a;
          dstPx[i + 1] = a;
          dstPx[i + 2] = a;
          dstPx[i + 3] = 255;
        }
        mctx.putImageData(maskImgData, 0, 0);
        const alphaBlob = await new Promise<Blob | null>((resolve) =>
          maskCanvas.toBlob((b) => resolve(b), "image/png")
        );
        if (!alphaBlob) return;

        let uploadOrig: Blob | File | null = originalFile;
        if (!uploadOrig && originalCanvasRef.current) {
          uploadOrig = await new Promise<Blob | null>((resolve) =>
            originalCanvasRef.current!.toBlob((b) => resolve(b), "image/png")
          );
        }
        if (!uploadOrig) return;

        const fd = new FormData();
        fd.append("file", uploadOrig, originalFile?.name || "original.png");
        fd.append("alpha", alphaBlob, "alpha.png");
        fd.append("selection", JSON.stringify(selection));

        const res = await fetch(`${API_BASE}/api/bg/click-remove`, {
          method: "POST",
          body: fd,
        });
        if (!res.ok) {
          const errJson = await res.json().catch(() => null);
          setClickNotice(errJson?.detail || "Click Remove failed. Please try again.");
          return;
        }
        if (res.headers.get("X-Click-Remove-Rejected") === "true") {
          setClickNotice("Could not isolate that object, try a rectangle or use Erase");
          return;
        }

        const newAlphaBlob = await res.blob();
        const newAlphaUrl = URL.createObjectURL(newAlphaBlob);
        try {
          const maskImg = new Image();
          await new Promise<void>((resolve, reject) => {
            maskImg.onload = () => resolve();
            maskImg.onerror = () => reject(new Error("Failed to read returned mask."));
            maskImg.src = newAlphaUrl;
          });
          mctx.clearRect(0, 0, maskCanvas.width, maskCanvas.height);
          mctx.drawImage(maskImg, 0, 0, maskCanvas.width, maskCanvas.height);
          const updatedMaskPx = mctx.getImageData(0, 0, maskCanvas.width, maskCanvas.height).data;
          for (let i = 0; i < srcPx.length; i += 4) {
            srcPx[i + 3] = updatedMaskPx[i];
          }
          ctx.putImageData(currentData, 0, 0);
          await commitHistory(newAlphaBlob);
        } finally {
          URL.revokeObjectURL(newAlphaUrl);
        }
      } catch {
        setClickNotice("Could not isolate that object, try a rectangle or use Erase");
      } finally {
        setIsClickRemoving(false);
      }
    },
    [commitHistory, isClickRemoving, originalFile]
  );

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
            onClick={() => {
              setMode("click_remove");
              setClickNotice(null);
            }}
            title="Click or drag a rectangle around an attached object to remove"
            className={`flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 font-medium transition-colors ${
              mode === "click_remove"
                ? "bg-amber-600 text-white"
                : "bg-zinc-100 dark:bg-zinc-800 text-zinc-700 dark:text-zinc-300"
            }`}
          >
            <MousePointerClick className="h-3.5 w-3.5" />
            Click Remove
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

      {clickNotice && (
        <div
          role="status"
          className="flex items-center justify-between gap-2 rounded-xl border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
        >
          <span className="flex items-center gap-1.5">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
            {clickNotice}
          </span>
          <button
            type="button"
            onClick={() => setClickNotice(null)}
            className="underline"
          >
            Dismiss
          </button>
        </div>
      )}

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
              const pt = getCanvasPoint(e);
              if (mode === "click_remove") {
                if (isClickRemoving) return;
                clickStartRef.current = {
                  clientX: e.clientX,
                  clientY: e.clientY,
                  canvasX: pt.x,
                  canvasY: pt.y,
                  origX: pt.origX,
                  origY: pt.origY,
                };
                setDragRectPreview(null);
                return;
              }
              isDrawingRef.current = true;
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
              if (mode === "click_remove" && clickStartRef.current) {
                const dx = e.clientX - clickStartRef.current.clientX;
                const dy = e.clientY - clickStartRef.current.clientY;
                if (Math.hypot(dx, dy) >= 6) {
                  const box = e.currentTarget.parentElement?.parentElement?.getBoundingClientRect();
                  if (box) {
                    const x0 = Math.min(clickStartRef.current.clientX, e.clientX) - box.left;
                    const y0 = Math.min(clickStartRef.current.clientY, e.clientY) - box.top;
                    const w = Math.abs(dx);
                    const h = Math.abs(dy);
                    setDragRectPreview({ left: x0, top: y0, width: w, height: h });
                  }
                }
                return;
              }
              if (!isDrawingRef.current || !lastPosRef.current) return;
              const pt = getCanvasPoint(e);
              paintStroke(lastPosRef.current, { x: pt.x, y: pt.y }, pt.scaledRadius);
              lastPosRef.current = { x: pt.x, y: pt.y };
            }}
            onPointerUp={(e) => {
              if (isPanningRef.current) {
                isPanningRef.current = false;
                return;
              }
              if (mode === "click_remove" && clickStartRef.current) {
                const start = clickStartRef.current;
                clickStartRef.current = null;
                setDragRectPreview(null);
                const pt = getCanvasPoint(e);
                const moved = Math.hypot(e.clientX - start.clientX, e.clientY - start.clientY);
                if (moved >= 6) {
                  const rx0 = Math.min(start.origX, pt.origX);
                  const ry0 = Math.min(start.origY, pt.origY);
                  const rx1 = Math.max(start.origX, pt.origX);
                  const ry1 = Math.max(start.origY, pt.origY);
                  void runClickRemove({ rect: [rx0, ry0, rx1, ry1] });
                } else {
                  void runClickRemove({ x: start.origX, y: start.origY });
                }
                return;
              }
              if (!isDrawingRef.current) return;
              isDrawingRef.current = false;
              lastPosRef.current = null;
              void commitHistory();
            }}
            onPointerCancel={() => {
              isPanningRef.current = false;
              isDrawingRef.current = false;
              lastPosRef.current = null;
              clickStartRef.current = null;
              setDragRectPreview(null);
            }}
            className={`max-h-full max-w-full touch-none object-contain ${
              mode === "pan" ? "cursor-grab active:cursor-grabbing" : "cursor-crosshair"
            }`}
          />
        </div>

        {dragRectPreview && (
          <div
            className="pointer-events-none absolute border-2 border-dashed border-amber-500 bg-amber-400/15"
            style={{
              left: dragRectPreview.left,
              top: dragRectPreview.top,
              width: dragRectPreview.width,
              height: dragRectPreview.height,
            }}
          />
        )}

        {isClickRemoving && (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-black/25 backdrop-blur-[1px]">
            <div className="inline-flex items-center gap-2 rounded-xl bg-zinc-900/90 px-3.5 py-2 text-xs font-medium text-white shadow-md">
              <Loader2 className="h-4 w-4 animate-spin text-amber-400" />
              Removing object...
            </div>
          </div>
        )}
      </div>
      <p className="text-[11px] text-zinc-500 dark:text-zinc-400">
        Tip: Use <span className="font-mono">[</span> / <span className="font-mono">]</span> for brush size, <span className="font-mono">E</span> Erase, <span className="font-mono">R</span> Restore, <span className="font-mono">Click Remove</span> (click or drag a box), <span className="font-mono">Ctrl+Z</span> Undo.
      </p>
    </div>
  );
}
