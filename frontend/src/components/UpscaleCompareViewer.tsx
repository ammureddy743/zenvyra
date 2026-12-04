"use client";

import React, { useEffect, useRef, useState } from "react";
import { Layers, ScanSearch, SplitSquareHorizontal } from "lucide-react";
import { BeforeAfterSlider } from "./BeforeAfterSlider";

interface UpscaleCompareViewerProps {
  beforeSrc: string;
  afterSrc: string;
  scale: 2 | 4;
  outDims: { w: number; h: number } | null;
}

const CROP_VIEW_SIZE = 380;

export function UpscaleCompareViewer({
  beforeSrc,
  afterSrc,
  scale,
  outDims,
}: UpscaleCompareViewerProps) {
  const [viewMode, setViewMode] = useState<"slider" | "zoom100">("slider");
  const [showDiffMap, setShowDiffMap] = useState(false);
  const [focusFrac, setFocusFrac] = useState({ x: 0.5, y: 0.5 });
  const [loadedSize, setLoadedSize] = useState<{ w: number; h: number } | null>(
    outDims
  );

  const origCanvasRef = useRef<HTMLCanvasElement>(null);
  const aiCanvasRef = useRef<HTMLCanvasElement>(null);
  const diffCanvasRef = useRef<HTMLCanvasElement>(null);
  const draggingRef = useRef(false);
  const dragStartRef = useRef({ x: 0, y: 0, fx: 0.5, fy: 0.5 });

  useEffect(() => {
    if (viewMode !== "zoom100") return;

    let cancelled = false;
    const origImg = new Image();
    const aiImg = new Image();
    let loadedCount = 0;

    const renderCrops = () => {
      if (cancelled || loadedCount < 2) return;
      const targetW = outDims?.w || aiImg.naturalWidth || 1;
      const targetH = outDims?.h || aiImg.naturalHeight || 1;
      setLoadedSize({ w: targetW, h: targetH });

      const cropW = Math.min(CROP_VIEW_SIZE, targetW);
      const cropH = Math.min(CROP_VIEW_SIZE, targetH);

      const maxSx = Math.max(0, targetW - cropW);
      const maxSy = Math.max(0, targetH - cropH);
      const sx = Math.round(focusFrac.x * maxSx);
      const sy = Math.round(focusFrac.y * maxSy);

      const origCanvas = origCanvasRef.current;
      const aiCanvas = aiCanvasRef.current;
      if (!origCanvas || !aiCanvas) return;

      origCanvas.width = cropW;
      origCanvas.height = cropH;
      aiCanvas.width = cropW;
      aiCanvas.height = cropH;

      const oCtx = origCanvas.getContext("2d");
      const aCtx = aiCanvas.getContext("2d");
      if (!oCtx || !aCtx) return;

      // Render bicubic-equivalent high-quality smoothed original at 100% output resolution.
      const scaleX = origImg.naturalWidth / targetW;
      const scaleY = origImg.naturalHeight / targetH;
      oCtx.imageSmoothingEnabled = true;
      oCtx.imageSmoothingQuality = "high";
      oCtx.clearRect(0, 0, cropW, cropH);
      oCtx.drawImage(
        origImg,
        sx * scaleX,
        sy * scaleY,
        cropW * scaleX,
        cropH * scaleY,
        0,
        0,
        cropW,
        cropH
      );

      aCtx.imageSmoothingEnabled = false;
      aCtx.clearRect(0, 0, cropW, cropH);
      aCtx.drawImage(aiImg, sx, sy, cropW, cropH, 0, 0, cropW, cropH);

      const diffCanvas = diffCanvasRef.current;
      if (showDiffMap && diffCanvas) {
        diffCanvas.width = cropW;
        diffCanvas.height = cropH;
        const dCtx = diffCanvas.getContext("2d");
        if (dCtx) {
          const origData = oCtx.getImageData(0, 0, cropW, cropH);
          const aiData = aCtx.getImageData(0, 0, cropW, cropH);
          const outData = dCtx.createImageData(cropW, cropH);
          const od = origData.data;
          const ad = aiData.data;
          const dd = outData.data;
          const gain = 6;
          for (let i = 0; i < dd.length; i += 4) {
            dd[i] = Math.min(255, Math.abs(ad[i] - od[i]) * gain);
            dd[i + 1] = Math.min(255, Math.abs(ad[i + 1] - od[i + 1]) * gain);
            dd[i + 2] = Math.min(255, Math.abs(ad[i + 2] - od[i + 2]) * gain);
            dd[i + 3] = 255;
          }
          dCtx.putImageData(outData, 0, 0);
        }
      }
    };

    const onLoad = () => {
      loadedCount += 1;
      renderCrops();
    };
    origImg.onload = onLoad;
    aiImg.onload = onLoad;
    origImg.src = beforeSrc;
    aiImg.src = afterSrc;

    return () => {
      cancelled = true;
    };
  }, [viewMode, beforeSrc, afterSrc, outDims, focusFrac, showDiffMap]);

  const handleNavigatorClick = (e: React.MouseEvent<HTMLDivElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const fx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const fy = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
    setFocusFrac({ x: fx, y: fy });
  };

  const handleCropPointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    draggingRef.current = true;
    dragStartRef.current = {
      x: e.clientX,
      y: e.clientY,
      fx: focusFrac.x,
      fy: focusFrac.y,
    };
    e.currentTarget.setPointerCapture(e.pointerId);
  };

  const handleCropPointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (!draggingRef.current || !loadedSize) return;
    const maxPanX = Math.max(1, loadedSize.w - CROP_VIEW_SIZE);
    const maxPanY = Math.max(1, loadedSize.h - CROP_VIEW_SIZE);
    const dx = e.clientX - dragStartRef.current.x;
    const dy = e.clientY - dragStartRef.current.y;
    setFocusFrac({
      x: Math.max(0, Math.min(1, dragStartRef.current.fx - dx / maxPanX)),
      y: Math.max(0, Math.min(1, dragStartRef.current.fy - dy / maxPanY)),
    });
  };

  const handleCropPointerUp = () => {
    draggingRef.current = false;
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 px-3 py-2 text-xs">
        <div className="inline-flex items-center gap-1 rounded-lg border border-zinc-200 dark:border-zinc-700 p-0.5">
          <button
            type="button"
            onClick={() => setViewMode("slider")}
            className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 font-medium transition-colors ${
              viewMode === "slider"
                ? "bg-violet-600 text-white"
                : "text-zinc-600 dark:text-zinc-300 hover:bg-zinc-100 dark:hover:bg-zinc-800"
            }`}
          >
            <SplitSquareHorizontal className="h-3.5 w-3.5" />
            Before / After Slider
          </button>
          <button
            type="button"
            onClick={() => setViewMode("zoom100")}
            className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 font-medium transition-colors ${
              viewMode === "zoom100"
                ? "bg-violet-600 text-white"
                : "text-zinc-600 dark:text-zinc-300 hover:bg-zinc-100 dark:hover:bg-zinc-800"
            }`}
          >
            <ScanSearch className="h-3.5 w-3.5" />
            100% Zoom
          </button>
        </div>

        <label className="inline-flex cursor-pointer items-center gap-2 font-medium text-zinc-700 dark:text-zinc-300">
          <input
            type="checkbox"
            checked={showDiffMap}
            onChange={(e) => {
              const checked = e.target.checked;
              setShowDiffMap(checked);
              if (checked) setViewMode("zoom100");
            }}
            className="h-4 w-4 rounded accent-violet-600"
          />
          <Layers className="h-3.5 w-3.5 text-violet-500" />
          Show difference map
        </label>
      </div>

      {viewMode === "slider" ? (
        <BeforeAfterSlider
          beforeSrc={beforeSrc}
          afterSrc={afterSrc}
          beforeLabel="Original"
          afterLabel={`${scale}× AI Result`}
        />
      ) : (
        <div className="space-y-3 rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-4">
          <div className="flex flex-wrap items-center justify-between gap-3 text-xs text-zinc-500 dark:text-zinc-400">
            <span>
              1:1 pixel inspection — drag either crop or click the thumbnail to move region
            </span>
            <div
              onClick={handleNavigatorClick}
              title="Click to inspect region"
              className="relative h-14 w-24 cursor-crosshair overflow-hidden rounded-lg border border-zinc-300 dark:border-zinc-700 bg-zinc-100 dark:bg-zinc-800"
            >
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img
                src={afterSrc}
                alt="Crop navigator"
                className="h-full w-full object-contain"
              />
              <div
                style={{
                  left: `${focusFrac.x * 100}%`,
                  top: `${focusFrac.y * 100}%`,
                }}
                className="pointer-events-none absolute h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-sm border-2 border-violet-500 bg-violet-500/30"
              />
            </div>
          </div>

          <div
            className={`grid gap-4 ${
              showDiffMap ? "grid-cols-1 md:grid-cols-3" : "grid-cols-1 md:grid-cols-2"
            }`}
          >
            <div className="space-y-1.5">
              <div className="text-xs font-semibold text-zinc-600 dark:text-zinc-300">
                Original (Bicubic Reference)
              </div>
              <div className="overflow-hidden rounded-xl border border-zinc-200 dark:border-zinc-800 bg-zinc-950 flex items-center justify-center">
                <canvas
                  ref={origCanvasRef}
                  onPointerDown={handleCropPointerDown}
                  onPointerMove={handleCropPointerMove}
                  onPointerUp={handleCropPointerUp}
                  className="max-w-full cursor-grab active:cursor-grabbing"
                />
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="text-xs font-semibold text-violet-600 dark:text-violet-400">
                AI Result ({scale}×)
              </div>
              <div className="overflow-hidden rounded-xl border border-zinc-200 dark:border-zinc-800 bg-zinc-950 flex items-center justify-center">
                <canvas
                  ref={aiCanvasRef}
                  onPointerDown={handleCropPointerDown}
                  onPointerMove={handleCropPointerMove}
                  onPointerUp={handleCropPointerUp}
                  className="max-w-full cursor-grab active:cursor-grabbing"
                />
              </div>
            </div>

            {showDiffMap && (
              <div className="space-y-1.5">
                <div className="text-xs font-semibold text-amber-600 dark:text-amber-400">
                  Difference Map (6× Amplified)
                </div>
                <div className="overflow-hidden rounded-xl border border-zinc-200 dark:border-zinc-800 bg-zinc-950 flex items-center justify-center">
                  <canvas
                    ref={diffCanvasRef}
                    onPointerDown={handleCropPointerDown}
                    onPointerMove={handleCropPointerMove}
                    onPointerUp={handleCropPointerUp}
                    className="max-w-full cursor-grab active:cursor-grabbing"
                  />
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
