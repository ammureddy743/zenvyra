"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  ImagePlus,
  Info,
  Loader2,
  Maximize2,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { useCredits } from "./CreditsContext";
import { useToolHandoff } from "./ToolHandoffContext";
import { SendToToolBar } from "./SendToToolBar";
import { UpscaleCompareViewer } from "./UpscaleCompareViewer";
import { API_BASE, fetchWithBackendWakeup, warmBackendHealth } from "@/lib/api";

const MAX_BYTES = 20 * 1024 * 1024;
const MAX_OUTPUT_PIXELS = 64_000_000;
const ACCEPTED_TYPES = new Set(["image/jpeg", "image/jpg", "image/png", "image/webp"]);

type PresetId = "original" | "balanced" | "max_detail" | "custom";

interface PresetConfig {
  id: Exclude<PresetId, "custom">;
  label: string;
  desc: string;
  fidelity: number;
  sharpen: number;
  faceStrength: number;
  faceEnhance: boolean;
  keepGrain: boolean;
}

const PRESETS: PresetConfig[] = [
  {
    id: "original",
    label: "Original look",
    desc: "Faithful to source skin, tone & texture",
    fidelity: 85,
    sharpen: 0.3,
    faceStrength: 30,
    faceEnhance: true,
    keepGrain: true,
  },
  {
    id: "balanced",
    label: "Balanced",
    desc: "Natural cleanup with crisp micro-detail",
    fidelity: 70,
    sharpen: 0.6,
    faceStrength: 40,
    faceEnhance: true,
    keepGrain: true,
  },
  {
    id: "max_detail",
    label: "Max detail",
    desc: "Stronger AI texture & edge recovery",
    fidelity: 40,
    sharpen: 1.0,
    faceStrength: 60,
    faceEnhance: true,
    keepGrain: true,
  },
];

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function UpscalerStudio() {
  const searchParams = useSearchParams();
  const { credits, consumeCredit } = useCredits();
  const { consumePendingFile } = useToolHandoff();
  const fileInputRef = useRef<HTMLInputElement>(null);

  const [file, setFile] = useState<File | null>(null);
  const [inputDims, setInputDims] = useState<{ w: number; h: number } | null>(null);
  const [originalUrl, setOriginalUrl] = useState<string | null>(null);
  const [resultUrl, setResultUrl] = useState<string | null>(null);
  const [scale, setScale] = useState<2 | 4>(
    searchParams.get("scale") === "4" ? 4 : 2
  );

  const [preset, setPreset] = useState<PresetId>("original");
  const [fidelity, setFidelity] = useState(85);
  const [sharpen, setSharpen] = useState(0.3);
  const [denoise, setDenoise] = useState(0);
  const [faceEnhance, setFaceEnhance] = useState(true);
  const [faceStrength, setFaceStrength] = useState(30);
  const [keepGrain, setKeepGrain] = useState(true);
  const [exportFormat, setExportFormat] = useState<"png" | "jpeg">("png");

  const [isDragging, setIsDragging] = useState(false);
  const [isProcessing, setIsProcessing] = useState(false);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [jobProgress, setJobProgress] = useState<{
    stage: string;
    progress: number;
    elapsed: number;
    queuePosition: number;
  } | null>(null);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [processingMs, setProcessingMs] = useState<number | null>(null);
  const [outDims, setOutDims] = useState<{ w: number; h: number } | null>(null);
  const [outBytes, setOutBytes] = useState<number | null>(null);
  const [denoiseHint, setDenoiseHint] = useState<string | null>(null);
  const [qualityWarning, setQualityWarning] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    warmBackendHealth();
  }, []);

  useEffect(() => {
    if (!isProcessing) return;
    const started = Date.now();
    const timer = setInterval(() => {
      setElapsedSec(Math.floor((Date.now() - started) / 1000));
    }, 500);
    return () => clearInterval(timer);
  }, [isProcessing]);

  useEffect(() => {
    if (searchParams.get("scale") === "4") setScale(4);
  }, [searchParams]);

  const handleSelectedFile = useCallback((selected: File) => {
    setErrorMsg(null);
    setResultUrl(null);
    setProcessingMs(null);
    setOutDims(null);
    setOutBytes(null);
    setDenoiseHint(null);
    setQualityWarning(null);

    if (!ACCEPTED_TYPES.has(selected.type.toLowerCase())) {
      setErrorMsg("Unsupported format. Please upload a JPG, PNG, or WebP image.");
      return;
    }
    if (selected.size > MAX_BYTES) {
      setErrorMsg("File exceeds the 20 MB limit.");
      return;
    }

    const objUrl = URL.createObjectURL(selected);
    setFile(selected);
    setOriginalUrl(objUrl);

    const probe = new Image();
    probe.onload = () => {
      setInputDims({ w: probe.naturalWidth, h: probe.naturalHeight });
    };
    probe.src = objUrl;
  }, []);

  useEffect(() => {
    const incoming = consumePendingFile();
    if (incoming) handleSelectedFile(incoming.file);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const applyPreset = (p: PresetConfig) => {
    setPreset(p.id);
    setFidelity(p.fidelity);
    setSharpen(p.sharpen);
    setFaceStrength(p.faceStrength);
    setFaceEnhance(p.faceEnhance);
    setKeepGrain(p.keepGrain);
  };

  const projectedOutPixels = inputDims
    ? inputDims.w * scale * (inputDims.h * scale)
    : 0;
  const exceedsMaxPixels = projectedOutPixels > MAX_OUTPUT_PIXELS;

  const runUpscale = async () => {
    if (!file) return;
    if (exceedsMaxPixels && inputDims) {
      setErrorMsg(
        `Requested ${scale}× output (${inputDims.w * scale}×${inputDims.h * scale}, ${(
          projectedOutPixels / 1_000_000
        ).toFixed(1)} MP) exceeds the 64 MP maximum output limit. Switch to 2× Resolution or upload a smaller image.`
      );
      return;
    }
    if (credits <= 0) {
      setErrorMsg("Daily free credits exhausted.");
      return;
    }
    setIsProcessing(true);
    setElapsedSec(0);
    setErrorMsg(null);
    setDenoiseHint(null);
    setQualityWarning(null);
    setJobProgress({
      stage: "Uploading image",
      progress: 1,
      elapsed: 0,
      queuePosition: 0,
    });

    try {
      const formData = new FormData();
      formData.append("file", file);
      formData.append("scale", String(scale));
      formData.append("fidelity", String(fidelity));
      formData.append("sharpen", String(sharpen));
      formData.append("denoise", String(denoise));
      formData.append("face_enhance", String(faceEnhance));
      formData.append("face_strength", String(faceStrength));
      formData.append("keep_grain", String(keepGrain));
      formData.append("export_format", exportFormat);

      const res = await fetchWithBackendWakeup("/api/v1/upscale/process", {
        method: "POST",
        body: formData,
      });

      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(err?.detail || err?.error || "Upscaling failed.");
      }

      const { job_id: jobId } = await res.json();
      if (!jobId) throw new Error("Upscale job was not created.");
      setActiveJobId(jobId);

      let transientErrors = 0;
      while (true) {
        const statusRes = await fetch(`${API_BASE}/api/v1/upscale/jobs/${jobId}`, {
          cache: "no-store",
        }).catch(() => null);

        if (!statusRes || !statusRes.ok) {
          transientErrors += 1;
          if (transientErrors > 4) {
            throw new Error("Lost connection while checking upscale progress.");
          }
          await new Promise((r) => window.setTimeout(r, 1200));
          continue;
        }
        transientErrors = 0;

        const status = await statusRes.json();
        setJobProgress({
          stage: status.stage || "Upscaling",
          progress: Number(status.progress) || 0,
          elapsed: Number(status.elapsed) || 0,
          queuePosition: Number(status.queue_position) || 0,
        });

        if (status.status === "error") {
          throw new Error(status.error || "Upscaling failed.");
        }
        if (status.status === "cancelled") {
          throw new Error("Upscaling cancelled.");
        }
        if (status.status === "complete") {
          const resultRes = await fetch(
            `${API_BASE}/api/v1/upscale/jobs/${jobId}/result`,
            { cache: "no-store" }
          );
          if (!resultRes.ok) {
            throw new Error("Could not download the upscaled image.");
          }

          const w = Number(resultRes.headers.get("X-Original-Width") || 0);
          const h = Number(resultRes.headers.get("X-Original-Height") || 0);
          if (w && h) setOutDims({ w, h });
          const ms = resultRes.headers.get("X-Processing-Ms");
          if (ms) setProcessingMs(Number(ms));
          const hint = resultRes.headers.get("X-Denoise-Hint");
          if (hint) setDenoiseHint(hint);
          const qWarn = resultRes.headers.get("X-Quality-Warning");
          if (qWarn) setQualityWarning(qWarn);

          const blob = await resultRes.blob();
          setOutBytes(blob.size);
          setResultUrl(URL.createObjectURL(blob));
          consumeCredit();
          break;
        }

        await new Promise((r) => window.setTimeout(r, 900));
      }
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Failed to upscale image.");
    } finally {
      setActiveJobId(null);
      setIsProcessing(false);
    }
  };

  const handleCancelUpscale = async () => {
    if (!activeJobId) return;
    await fetch(`${API_BASE}/api/v1/upscale/jobs/${activeJobId}/cancel`, {
      method: "POST",
    }).catch(() => {});
  };

  const handleDownload = () => {
    if (!resultUrl || !file) return;
    const base = file.name.replace(/\.[^/.]+$/, "");
    const a = document.createElement("a");
    a.href = resultUrl;
    a.download = `${base}-zenvyra-${scale}x.${exportFormat === "jpeg" ? "jpg" : "png"}`;
    a.click();
  };

  return (
    <div className="mx-auto max-w-7xl px-4 py-8 sm:px-6 lg:px-8">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="inline-flex items-center gap-1.5 rounded-full border border-violet-200 dark:border-violet-900/60 bg-violet-50 dark:bg-violet-950/40 px-3 py-1 text-xs font-medium text-violet-700 dark:text-violet-300 mb-2">
            <Maximize2 className="h-3.5 w-3.5" />
            Tool 2 • Image Upscaler
          </div>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight">
            AI Image Upscaler
          </h1>
          <p className="text-sm text-zinc-600 dark:text-zinc-400 mt-1">
            Faithful 2× or 4× upscaling with Real-ESRGAN, frequency fidelity blend, and natural face restoration.
          </p>
        </div>

        {file && (
          <button
            type="button"
            onClick={() => {
              setFile(null);
              setInputDims(null);
              setOriginalUrl(null);
              setResultUrl(null);
              setOutDims(null);
              setOutBytes(null);
              setDenoiseHint(null);
              setQualityWarning(null);
              setErrorMsg(null);
            }}
            className="inline-flex items-center gap-1.5 rounded-xl border border-zinc-200 dark:border-zinc-800 px-3.5 py-2 text-xs font-medium hover:bg-zinc-100 dark:hover:bg-zinc-900"
          >
            <Trash2 className="h-3.5 w-3.5" />
            New Image
          </button>
        )}
      </div>

      {errorMsg && (
        <div className="mb-5 flex items-start gap-3 rounded-xl border border-rose-300 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/30 p-3.5 text-sm text-rose-900 dark:text-rose-200">
          <AlertTriangle className="h-5 w-5 shrink-0 text-rose-500 mt-0.5" />
          <p>{errorMsg}</p>
        </div>
      )}

      {denoiseHint && (
        <div className="mb-5 flex items-start gap-3 rounded-xl border border-amber-300 dark:border-amber-800 bg-amber-50 dark:bg-amber-950/30 p-3.5 text-sm text-amber-900 dark:text-amber-200">
          <Info className="h-5 w-5 shrink-0 text-amber-500 mt-0.5" />
          <p>{denoiseHint} (denoise capped at 0.3 to preserve detail).</p>
        </div>
      )}

      {qualityWarning && (
        <div className="mb-5 flex items-start gap-3 rounded-xl border border-amber-300 dark:border-amber-800 bg-amber-50 dark:bg-amber-950/30 p-3.5 text-sm text-amber-900 dark:text-amber-200">
          <Info className="h-5 w-5 shrink-0 text-amber-500 mt-0.5" />
          <p>{qualityWarning}</p>
        </div>
      )}

      {!originalUrl ? (
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setIsDragging(true);
          }}
          onDragLeave={() => setIsDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setIsDragging(false);
            const f = e.dataTransfer.files?.[0];
            if (f) handleSelectedFile(f);
          }}
          onClick={() => fileInputRef.current?.click()}
          className={`flex min-h-[260px] sm:min-h-[360px] cursor-pointer flex-col items-center justify-center rounded-3xl border-2 border-dashed p-5 sm:p-8 text-center transition-all ${
            isDragging
              ? "border-violet-500 bg-violet-50/50 dark:bg-violet-950/20"
              : "border-zinc-300 dark:border-zinc-800 bg-white dark:bg-zinc-900/50 hover:border-violet-400"
          }`}
        >
          <input
            ref={fileInputRef}
            type="file"
            accept="image/jpeg,image/png,image/webp"
            className="hidden"
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) handleSelectedFile(f);
            }}
          />
          <div className="mb-4 flex h-16 w-16 items-center justify-center rounded-2xl bg-violet-500/15 text-violet-600 dark:text-violet-400">
            <ImagePlus className="h-8 w-8" />
          </div>
          <h2 className="text-lg font-semibold">Drag &amp; drop a photo to upscale</h2>
          <p className="mt-1.5 text-sm text-zinc-500 dark:text-zinc-400">
            JPG, PNG, WebP up to 20 MB (max 64 MP output)
          </p>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
          <div className="lg:col-span-8 space-y-3">
            {isProcessing && resultUrl && (
              <div className="rounded-xl border border-violet-300 dark:border-violet-800 bg-violet-50 dark:bg-violet-950/30 p-3 text-xs">
                <div className="flex items-center justify-between gap-2 mb-1.5">
                  <span className="font-semibold text-violet-900 dark:text-violet-200">
                    {jobProgress?.stage || "Upscaling"} ({jobProgress?.progress ?? 0}%) •{" "}
                    {Math.max(elapsedSec, Math.round(jobProgress?.elapsed ?? 0))}s
                  </span>
                  {activeJobId && (
                    <button
                      type="button"
                      onClick={handleCancelUpscale}
                      className="rounded-md border border-violet-300 dark:border-violet-700 px-2 py-0.5 font-medium hover:bg-violet-100 dark:hover:bg-violet-900"
                    >
                      Cancel
                    </button>
                  )}
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-violet-200 dark:bg-violet-900">
                  <div
                    className="h-full bg-violet-600 transition-all duration-300"
                    style={{ width: `${Math.max(4, jobProgress?.progress ?? 4)}%` }}
                  />
                </div>
              </div>
            )}
            {resultUrl ? (
              <>
                {processingMs !== null && (
                  <div className="flex flex-wrap items-center justify-end gap-2 text-xs text-emerald-600 dark:text-emerald-400 font-medium">
                    <CheckCircle2 className="h-4 w-4" />
                    <span>Upscaled in {(processingMs / 1000).toFixed(2)}s</span>
                    {outDims && <span>• {outDims.w}×{outDims.h}px</span>}
                    {outBytes !== null && <span>• {formatFileSize(outBytes)}</span>}
                  </div>
                )}
                <UpscaleCompareViewer
                  beforeSrc={originalUrl}
                  afterSrc={resultUrl}
                  scale={scale}
                  outDims={outDims}
                />
              </>
            ) : (
              <div className="relative aspect-[4/3] w-full overflow-hidden rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-zinc-100 dark:bg-zinc-900 flex items-center justify-center">
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img
                  src={originalUrl}
                  alt="Preview"
                  className="max-h-full max-w-full object-contain"
                />
                {isProcessing && (
                  <div className="absolute inset-0 flex flex-col items-center justify-center bg-black/65 backdrop-blur-sm text-white px-6 text-center">
                    <Loader2 className="h-10 w-10 animate-spin text-violet-400 mb-3" />
                    <p className="text-sm font-semibold">
                      {jobProgress?.stage || `Upscaling ${scale}× cleanly...`}{" "}
                      ({Math.max(elapsedSec, Math.round(jobProgress?.elapsed ?? 0))}s)
                    </p>
                    {jobProgress && jobProgress.queuePosition > 0 && (
                      <p className="mt-1 text-xs text-amber-300">
                        Queue position: #{jobProgress.queuePosition}
                      </p>
                    )}
                    <div className="mt-3 h-2 w-64 max-w-full overflow-hidden rounded-full bg-white/20">
                      <div
                        className="h-full bg-violet-400 transition-all duration-300"
                        style={{ width: `${Math.max(4, jobProgress?.progress ?? 4)}%` }}
                      />
                    </div>
                    <p className="mt-1.5 text-xs text-zinc-300">
                      {jobProgress?.progress ?? 0}% complete
                    </p>
                    {activeJobId && (
                      <button
                        type="button"
                        onClick={handleCancelUpscale}
                        className="mt-3 rounded-lg border border-white/30 px-3 py-1 text-xs font-medium hover:bg-white/10"
                      >
                        Cancel
                      </button>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="lg:col-span-4">
            <div className="rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-5 space-y-5">
              <div>
                <div className="flex items-center justify-between mb-2">
                  <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-500">
                    Upscale Factor
                  </label>
                  {inputDims && (
                    <span className="font-mono text-[11px] text-zinc-500">
                      → {inputDims.w * scale}×{inputDims.h * scale}px
                    </span>
                  )}
                </div>
                <div className="grid grid-cols-2 gap-2 text-xs">
                  {([2, 4] as const).map((s) => (
                    <button
                      key={s}
                      type="button"
                      onClick={() => setScale(s)}
                      className={`rounded-xl border py-2.5 font-semibold ${
                        scale === s
                          ? "border-violet-500 bg-violet-50 dark:bg-violet-950/30 text-violet-700 dark:text-violet-300"
                          : "border-zinc-200 dark:border-zinc-800"
                      }`}
                    >
                      {s}× Resolution
                    </button>
                  ))}
                </div>
                {exceedsMaxPixels && (
                  <p className="mt-2 text-xs text-rose-600 dark:text-rose-400">
                    Output exceeds 64 MP limit—choose 2× Resolution or a smaller photo.
                  </p>
                )}
              </div>

              <div>
                <div className="flex items-center justify-between mb-2">
                  <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-500">
                    Preset
                  </label>
                  {preset === "custom" && (
                    <span className="rounded-full bg-violet-500/15 px-2 py-0.5 text-[11px] font-semibold text-violet-600 dark:text-violet-300">
                      Custom
                    </span>
                  )}
                </div>
                <div className="grid grid-cols-3 gap-1.5 text-xs">
                  {PRESETS.map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      onClick={() => applyPreset(p)}
                      title={p.desc}
                      className={`rounded-xl border px-2 py-2 font-semibold transition-colors ${
                        preset === p.id
                          ? "border-violet-500 bg-violet-50 dark:bg-violet-950/30 text-violet-700 dark:text-violet-300"
                          : "border-zinc-200 dark:border-zinc-800 hover:border-zinc-300 dark:hover:border-zinc-700"
                      }`}
                    >
                      {p.label}
                    </button>
                  ))}
                </div>
              </div>

              <div>
                <div className="flex justify-between text-xs mb-1">
                  <span>Fidelity (Original Detail)</span>
                  <span className="font-mono text-zinc-500">{fidelity}%</span>
                </div>
                <input
                  type="range"
                  min={0}
                  max={100}
                  step={5}
                  value={fidelity}
                  onChange={(e) => {
                    setFidelity(Number(e.target.value));
                    setPreset("custom");
                  }}
                  className="w-full accent-violet-600"
                />
              </div>

              <div>
                <div className="flex justify-between text-xs mb-1">
                  <span>Detail Sharpen</span>
                  <span className="font-mono text-zinc-500">{sharpen.toFixed(1)}</span>
                </div>
                <input
                  type="range"
                  min={0}
                  max={2}
                  step={0.1}
                  value={sharpen}
                  onChange={(e) => {
                    setSharpen(Number(e.target.value));
                    setPreset("custom");
                  }}
                  className="w-full accent-violet-600"
                />
              </div>

              <div>
                <div className="flex justify-between text-xs mb-1">
                  <span>Pre-Denoise</span>
                  <span className="font-mono text-zinc-500">{denoise.toFixed(1)}</span>
                </div>
                <input
                  type="range"
                  min={0}
                  max={2}
                  step={0.1}
                  value={denoise}
                  onChange={(e) => setDenoise(Number(e.target.value))}
                  className="w-full accent-violet-600"
                />
              </div>

              <div className="space-y-3 rounded-xl border border-zinc-200 dark:border-zinc-800 p-3">
                <label className="flex items-center justify-between text-xs font-medium cursor-pointer">
                  <span>Face enhancement</span>
                  <input
                    type="checkbox"
                    checked={faceEnhance}
                    onChange={(e) => {
                      setFaceEnhance(e.target.checked);
                      setPreset("custom");
                    }}
                    className="h-4 w-4 rounded accent-violet-600"
                  />
                </label>

                {faceEnhance && (
                  <div>
                    <div className="flex justify-between text-xs mb-1">
                      <span className="text-zinc-500">Face strength</span>
                      <span className="font-mono text-zinc-500">{faceStrength}%</span>
                    </div>
                    <input
                      type="range"
                      min={0}
                      max={100}
                      step={5}
                      value={faceStrength}
                      onChange={(e) => {
                        setFaceStrength(Number(e.target.value));
                        setPreset("custom");
                      }}
                      className="w-full accent-violet-600"
                    />
                  </div>
                )}

                <label className="flex items-center justify-between text-xs font-medium cursor-pointer pt-1 border-t border-zinc-200 dark:border-zinc-800">
                  <span>Keep natural grain</span>
                  <input
                    type="checkbox"
                    checked={keepGrain}
                    onChange={(e) => {
                      setKeepGrain(e.target.checked);
                      setPreset("custom");
                    }}
                    className="h-4 w-4 rounded accent-violet-600"
                  />
                </label>
              </div>

              <div className="grid grid-cols-2 gap-2 text-xs">
                {(["png", "jpeg"] as const).map((fmt) => (
                  <button
                    key={fmt}
                    type="button"
                    onClick={() => setExportFormat(fmt)}
                    className={`rounded-lg border py-2 font-medium uppercase ${
                      exportFormat === fmt
                        ? "border-violet-500 bg-violet-50 dark:bg-violet-950/30 text-violet-700 dark:text-violet-300"
                        : "border-zinc-200 dark:border-zinc-800"
                    }`}
                  >
                    {fmt === "jpeg" ? "JPEG (98%)" : "PNG (Lossless)"}
                  </button>
                ))}
              </div>

              <button
                type="button"
                onClick={runUpscale}
                disabled={isProcessing || exceedsMaxPixels}
                className="w-full flex items-center justify-center gap-2 rounded-xl bg-gradient-to-r from-violet-600 via-fuchsia-600 to-cyan-600 px-4 py-3 text-sm font-semibold text-white hover:opacity-95 disabled:opacity-50"
              >
                {isProcessing ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" />
                    Upscaling...
                  </>
                ) : resultUrl ? (
                  <>
                    <RefreshCw className="h-4 w-4" />
                    Re-process
                  </>
                ) : (
                  <>
                    <Maximize2 className="h-4 w-4" />
                    Upscale Image
                  </>
                )}
              </button>

              {resultUrl && (
                <>
                  {(outDims || outBytes !== null) && (
                    <div className="flex items-center justify-between rounded-xl border border-zinc-200 dark:border-zinc-800 bg-zinc-50 dark:bg-zinc-950/50 px-3 py-2 text-xs text-zinc-600 dark:text-zinc-300">
                      <span>Output size</span>
                      <span className="font-mono font-semibold">
                        {outDims ? `${outDims.w}×${outDims.h}px` : ""}
                        {outDims && outBytes !== null ? " • " : ""}
                        {outBytes !== null ? formatFileSize(outBytes) : ""}
                      </span>
                    </div>
                  )}
                  <button
                    type="button"
                    onClick={handleDownload}
                    className="w-full flex items-center justify-center gap-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition-colors"
                  >
                    <Download className="h-4 w-4" />
                    Download {exportFormat.toUpperCase()}
                  </button>
                  <SendToToolBar
                    imageUrl={resultUrl}
                    filename={file?.name || "zenvyra-upscaled.png"}
                    currentTool="upscaler"
                  />
                </>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
