"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Archive,
  BookmarkCheck,
  BookmarkPlus,
  Brush,
  CheckCircle2,
  Download,
  ImagePlus,
  Loader2,
  Lock,
  Palette,
  RefreshCw,
  SlidersHorizontal,
  Sparkles,
  SplitSquareHorizontal,
  Trash2,
} from "lucide-react";
import { BeforeAfterSlider } from "./BeforeAfterSlider";
import { BrushTouchupCanvas } from "./BrushTouchupCanvas";
import { useCredits } from "./CreditsContext";
import { useToolHandoff } from "./ToolHandoffContext";
import { SendToToolBar } from "./SendToToolBar";
import { API_BASE, fetchWithBackendWakeup } from "@/lib/api";
import { createZip } from "@/lib/zip";
import { makeAssetThumbnail, saveAsset as persistAsset } from "@/lib/assetLibrary";
import { getSupabaseClient } from "@/lib/supabase";

const MAX_BYTES = 100 * 1024 * 1024;
const IMAGE_EXT_RE = /\.(jpe?g|png|webp|gif|bmp|avif|tiff?|heic|heif)$/i;
const isImageFile = (file: File) =>
  file.type.toLowerCase().startsWith("image/") || (!file.type && IMAGE_EXT_RE.test(file.name));

async function prepareUploadImage(file: File, maxSide = 6000): Promise<File> {
  if (typeof window === "undefined") return file;
  // Cloud Run enforces a 32 MB request body limit; keep uploads <= 24 MB.
  if (file.size <= 24 * 1024 * 1024) {
    return file;
  }
  const objectUrl = URL.createObjectURL(file);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("Could not decode image."));
      el.src = objectUrl;
    });
    const w = img.naturalWidth;
    const h = img.naturalHeight;
    const largest = Math.max(w, h);
    const scale = largest > maxSide ? maxSide / largest : 1;
    const targetW = Math.max(1, Math.round(w * scale));
    const targetH = Math.max(1, Math.round(h * scale));
    const canvas = document.createElement("canvas");
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext("2d");
    if (!ctx) return file;
    ctx.drawImage(img, 0, 0, targetW, targetH);
    const outType = file.type === "image/png" ? "image/png" : "image/jpeg";
    const blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob(resolve, outType, outType === "image/jpeg" ? 0.96 : undefined)
    );
    if (!blob) return file;
    const ext = outType === "image/png" ? "png" : "jpg";
    const baseName = file.name.replace(/\.[^/.]+$/, "") || "image";
    return new File([blob], `${baseName}.${ext}`, { type: outType });
  } catch {
    return file;
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}

async function getBackgroundAuthHeaders(): Promise<HeadersInit | undefined> {
  const supabase = getSupabaseClient();
  if (!supabase) return undefined;
  const { data } = await supabase.auth.getSession();
  return data.session?.access_token
    ? { Authorization: `Bearer ${data.session.access_token}` }
    : undefined;
}

type BgTier = "quick" | "balanced" | "portrait" | "pro" | "ultra";

type ExportFormat = "png" | "jpg" | "webp" | "tiff";
type StudioView = "compare" | "brush";
type BackdropMode = "transparent" | "color" | "image";

interface StageFeatures {
  max_output_px: number;
  formats: ExportFormat[];
  solid_bg: boolean;
  edge_sliders: boolean;
  mask_export: boolean;
  batch_max: number;
  erase_restore: boolean;
  hair_detail: boolean;
  drop_shadow: boolean;
  ecommerce_preset: boolean;
  keep_icc: boolean;
  presets: boolean;
  click_to_edit: boolean;
}

interface BgStage {
  id: BgTier;
  name: string;
  use_for: string;
  speed: string;
  best_for?: string[];
  min_ram_gb?: number;
  recommended?: boolean;
  features: StageFeatures;
}

const FALLBACK_STAGES: ReadonlyArray<BgStage> = [
  {
    id: "quick",
    name: "Proof",
    use_for: "Client previews, culling 100 photos",
    speed: "fastest",
    recommended: false,
    features: {
      max_output_px: 1600,
      formats: ["png"],
      solid_bg: true,
      edge_sliders: false,
      mask_export: false,
      batch_max: 50,
      erase_restore: false,
      hair_detail: false,
      drop_shadow: false,
      ecommerce_preset: false,
      keep_icc: false,
      presets: false,
      click_to_edit: false,
    },
  },
  {
    id: "balanced",
    name: "Standard",
    use_for: "Products, pets, everyday photos",
    speed: "fast",
    recommended: false,
    features: {
      max_output_px: 3000,
      formats: ["png", "jpg", "webp"],
      solid_bg: true,
      edge_sliders: true,
      mask_export: true,
      batch_max: 50,
      erase_restore: true,
      hair_detail: false,
      drop_shadow: true,
      ecommerce_preset: true,
      keep_icc: false,
      presets: true,
      click_to_edit: false,
    },
  },
  {
    id: "portrait",
    name: "Portrait",
    use_for: "Weddings, studio portraits, hair detail",
    speed: "medium",
    recommended: false,
    features: {
      max_output_px: 6000,
      formats: ["png", "jpg", "webp"],
      solid_bg: true,
      edge_sliders: true,
      mask_export: true,
      batch_max: 25,
      erase_restore: true,
      hair_detail: true,
      drop_shadow: false,
      ecommerce_preset: false,
      keep_icc: true,
      presets: true,
      click_to_edit: false,
    },
  },
  {
    id: "pro",
    name: "Studio",
    use_for: "Final delivery, jewellery, saree, white dress, tricky edges",
    speed: "thorough",
    recommended: true,
    features: {
      max_output_px: 6000,
      formats: ["png", "jpg", "webp", "tiff"],
      solid_bg: true,
      edge_sliders: true,
      mask_export: true,
      batch_max: 25,
      erase_restore: true,
      hair_detail: true,
      drop_shadow: true,
      ecommerce_preset: true,
      keep_icc: true,
      presets: true,
      click_to_edit: false,
    },
  },
  {
    id: "ultra",
    name: "Max",
    use_for: "Large prints, magazine, album covers",
    speed: "slowest",
    min_ram_gb: 6,
    recommended: false,
    features: {
      max_output_px: 8000,
      formats: ["png", "jpg", "webp", "tiff"],
      solid_bg: true,
      edge_sliders: true,
      mask_export: true,
      batch_max: 10,
      erase_restore: true,
      hair_detail: true,
      drop_shadow: true,
      ecommerce_preset: true,
      keep_icc: true,
      presets: true,
      click_to_edit: false,
    },
  },
];

// The API reports the stage it actually used as a tier id ("balanced"); the
// warning banner and the stage picker both speak in display names
// ("Standard"). Translate at the one point the id enters the UI, so a result
// line never disagrees with the banner above it. Ids are a fixed enum, so the
// static table is authoritative and avoids a stale closure over `stages`.
const STAGE_LABELS: Readonly<Record<string, string>> = Object.fromEntries(
  FALLBACK_STAGES.map((s) => [s.id, s.name])
);

function stageLabel(tierId: string): string {
  return STAGE_LABELS[tierId] ?? tierId;
}
type BatchStatus = "queued" | "processing" | "success" | "failed";
interface BatchItem {
  id: string;
  file: File;
  thumbUrl?: string;
  status: BatchStatus;
  resultUrl?: string;
  error?: string;
}

interface SavedBgPreset {
  name: string;
  tier: BgTier;
  feather: number;
  smooth: number;
  shiftEdge: number;
  hairDetail: number;
  backdropMode: BackdropMode;
  bgColor: string;
  dropShadowEnabled: boolean;
  shadowOpacity: number;
  shadowBlur: number;
  shadowOffsetY: number;
  ecommerceEnabled: boolean;
  ecommerceSize: number;
  ecommercePadding: number;
  ecommerceBg: string;
  exportFormat: ExportFormat;
  keepIcc: boolean;
}

const PRESETS_STORAGE_KEY = "zenvyra_bg_presets";

type PhotoTypeId =
  | "wedding"
  | "ecommerce"
  | "jewellery"
  | "pets"
  | "group"
  | "proof";

const PHOTO_TYPE_PRESETS: ReadonlyArray<{ id: PhotoTypeId; label: string }> = [
  { id: "wedding", label: "Wedding / Portrait" },
  { id: "ecommerce", label: "Product / E-commerce" },
  { id: "jewellery", label: "Jewellery / Saree" },
  { id: "pets", label: "Pets / Fur" },
  { id: "group", label: "Group photo" },
  { id: "proof", label: "Proof / Culling" },
];

const BG_PRESETS = [
  { id: "white", label: "White", hex: "#ffffff" },
  { id: "black", label: "Black", hex: "#000000" },
  { id: "light-grey", label: "Light grey", hex: "#f2f2f2" },
  { id: "studio-blue", label: "Studio blue", hex: "#dbeafe" },
] as const;

function getBgColorSlug(hex: string): string {
  const norm = hex.trim().toLowerCase();
  const preset = BG_PRESETS.find((p) => p.hex === norm);
  return preset ? preset.id : norm.replace(/^#/, "");
}

async function compositeCutoutOnBg(cutoutUrl: string, bgHex: string): Promise<Blob> {
  const img = new Image();
  img.crossOrigin = "anonymous";
  await new Promise<void>((resolve, reject) => {
    img.onload = () => resolve();
    img.onerror = () => reject(new Error("Failed to composite cached cutout."));
    img.src = cutoutUrl;
  });
  const canvas = document.createElement("canvas");
  canvas.width = img.naturalWidth;
  canvas.height = img.naturalHeight;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("Canvas context unavailable.");
  ctx.fillStyle = bgHex;
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(img, 0, 0);
  return new Promise<Blob>((resolve, reject) => {
    canvas.toBlob(
      (b) => (b ? resolve(b) : reject(new Error("Failed to encode PNG."))),
      "image/png"
    );
  });
}

const SAMPLES = [
  {
    id: "camera",
    label: "Studio Camera",
    svg: `<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600" viewBox="0 0 800 600">
      <defs>
        <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#1e1b4b"/><stop offset="100%" stop-color="#0f172a"/></linearGradient>
        <linearGradient id="metal" x1="0" y1="0" x2="1" y2="0"><stop offset="0%" stop-color="#27272a"/><stop offset="50%" stop-color="#52525b"/><stop offset="100%" stop-color="#18181b"/></linearGradient>
        <linearGradient id="lens" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#06b6d4"/><stop offset="100%" stop-color="#7c3aed"/></linearGradient>
      </defs>
      <rect width="800" height="600" fill="url(#bg)"/>
      <rect x="0" y="425" width="800" height="175" fill="#334155"/>
      <rect x="210" y="190" width="380" height="235" rx="28" fill="url(#metal)" stroke="#71717a" stroke-width="3"/>
      <path d="M315 190 L345 135 Q355 125 370 125 L430 125 Q445 125 455 135 L485 190 Z" fill="url(#metal)" stroke="#71717a" stroke-width="3"/>
      <circle cx="410" cy="308" r="105" fill="#09090b" stroke="#71717a" stroke-width="5"/>
      <circle cx="410" cy="308" r="76" fill="#18181b"/>
      <circle cx="410" cy="308" r="58" fill="url(#lens)"/>
      <ellipse cx="388" cy="285" rx="20" ry="11" transform="rotate(-25 388 285)" fill="#ffffff" opacity="0.35"/>
    </svg>`,
  },
  {
    id: "watch",
    label: "Luxury Watch",
    svg: `<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600" viewBox="0 0 800 600">
      <defs>
        <linearGradient id="bgw" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#0f766e"/><stop offset="100%" stop-color="#1e293b"/></linearGradient>
        <linearGradient id="steel" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#e4e4e7"/><stop offset="100%" stop-color="#52525b"/></linearGradient>
      </defs>
      <rect width="800" height="600" fill="url(#bgw)"/>
      <rect x="342" y="85" width="116" height="125" rx="16" fill="#18181b"/>
      <rect x="342" y="390" width="116" height="125" rx="16" fill="#18181b"/>
      <circle cx="400" cy="300" r="122" fill="url(#steel)"/>
      <circle cx="400" cy="300" r="100" fill="#09090b"/>
      <line x1="400" y1="300" x2="400" y2="232" stroke="#ffffff" stroke-width="7" stroke-linecap="round"/>
      <line x1="400" y1="300" x2="454" y2="330" stroke="#38bdf8" stroke-width="5" stroke-linecap="round"/>
    </svg>`,
  },
  {
    id: "bottle",
    label: "Studio Perfume",
    svg: `<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600" viewBox="0 0 800 600">
      <defs>
        <linearGradient id="bgp" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#831843"/><stop offset="100%" stop-color="#312e81"/></linearGradient>
        <linearGradient id="glass" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#f9a8d4"/><stop offset="100%" stop-color="#a855f7"/></linearGradient>
      </defs>
      <rect width="800" height="600" fill="url(#bgp)"/>
      <rect x="355" y="105" width="90" height="75" rx="12" fill="#e4e4e7"/>
      <rect x="372" y="180" width="56" height="32" fill="#a1a1aa"/>
      <rect x="290" y="212" width="220" height="275" rx="36" fill="url(#glass)" stroke="#ffffff" stroke-opacity="0.6" stroke-width="4"/>
      <rect x="335" y="285" width="130" height="95" rx="12" fill="#ffffff" opacity="0.9"/>
    </svg>`,
  },
];

async function svgToPngFile(svg: string, filename: string): Promise<File> {
  const svgBlob = new Blob([svg], { type: "image/svg+xml;charset=utf-8" });
  const svgUrl = URL.createObjectURL(svgBlob);
  try {
    const img = new Image();
    await new Promise<void>((resolve, reject) => {
      img.onload = () => resolve();
      img.onerror = () => reject(new Error("Failed to load sample."));
      img.src = svgUrl;
    });
    const canvas = document.createElement("canvas");
    canvas.width = 800;
    canvas.height = 600;
    const ctx = canvas.getContext("2d");
    ctx?.drawImage(img, 0, 0, 800, 600);
    const pngBlob = await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob((b) => (b ? resolve(b) : reject(new Error("Canvas failed"))), "image/png");
    });
    return new File([pngBlob], filename, { type: "image/png" });
  } finally {
    URL.revokeObjectURL(svgUrl);
  }
}

export function BackgroundRemoverStudio() {
  const { credits, isUnlimited, consumeCredit } = useCredits();
  const { consumePendingFile } = useToolHandoff();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const batchFileInputRef = useRef<HTMLInputElement>(null);
  const batchItemsRef = useRef<BatchItem[]>([]);
  const suggestSeqRef = useRef(0);
  const maskCacheRef = useRef<{ key: string; url: string } | null>(null);
  const solidCacheRef = useRef<Map<string, string>>(new Map());
  const processedEdgeSettingsRef = useRef<string | null>(null);
  const generatedBackgroundRef = useRef<string | null>(null);
  const backgroundGenerationSeqRef = useRef(0);

  const [file, setFile] = useState<File | null>(null);
  const [originalUrl, setOriginalUrl] = useState<string | null>(null);
  const [resultUrl, setResultUrl] = useState<string | null>(null);
  const [dimensions, setDimensions] = useState<{ w: number; h: number } | null>(null);

  const [stages, setStages] = useState<ReadonlyArray<BgStage>>(FALLBACK_STAGES);
  const [tier, setTier] = useState<BgTier>("pro");
  const [photoType, setPhotoType] = useState<PhotoTypeId | "">("");
  const [suggestedNote, setSuggestedNote] = useState<string | null>(null);
  const [tierUsed, setTierUsed] = useState<string | null>(null);
  const [exportFormat, setExportFormat] = useState<ExportFormat>("png");

  const [backdropMode, setBackdropMode] = useState<BackdropMode>("transparent");
  const [bgColor, setBgColor] = useState<string>("#ffffff");
  const [backgroundPrompt, setBackgroundPrompt] = useState("");
  const [generatedBackgroundUrl, setGeneratedBackgroundUrl] = useState<string | null>(null);
  const [isGeneratingBackground, setIsGeneratingBackground] = useState(false);
  const [backgroundGenerationStage, setBackgroundGenerationStage] = useState("Starting background generation");
  const [isDownloadingBg, setIsDownloadingBg] = useState<boolean>(false);

  const [feather, setFeather] = useState<number>(0);
  const [smooth, setSmooth] = useState<number>(0);
  const [shiftEdge, setShiftEdge] = useState<number>(0);
  const [hairDetail, setHairDetail] = useState<number>(100);

  const [dropShadowEnabled, setDropShadowEnabled] = useState<boolean>(false);
  const [shadowOpacity, setShadowOpacity] = useState<number>(25);
  const [shadowBlur, setShadowBlur] = useState<number>(30);
  const [shadowOffsetY, setShadowOffsetY] = useState<number>(12);

  const [ecommerceEnabled, setEcommerceEnabled] = useState<boolean>(false);
  const [ecommerceSize, setEcommerceSize] = useState<number>(2000);
  const [ecommercePadding, setEcommercePadding] = useState<number>(8);
  const [ecommerceBg, setEcommerceBg] = useState<string>("#ffffff");

  const [keepIcc, setKeepIcc] = useState<boolean>(true);
  const [savedPresets, setSavedPresets] = useState<SavedBgPreset[]>([]);
  const [presetNameInput, setPresetNameInput] = useState<string>("");
  const [selectedPresetName, setSelectedPresetName] = useState<string>("");

  const [outlinePx, setOutlinePx] = useState<number>(0);
  const [outlineColor, setOutlineColor] = useState<string>("#ffffff");
  const [trimTransparent, setTrimTransparent] = useState<boolean>(false);

  const [studioView, setStudioView] = useState<StudioView>("compare");
  const [isDragging, setIsDragging] = useState(false);
  const [batchMode, setBatchMode] = useState(false);
  const [batchItems, setBatchItems] = useState<BatchItem[]>([]);
  const [isBatchProcessing, setIsBatchProcessing] = useState(false);
  const [isProcessing, setIsProcessing] = useState(false);
  const [isDownloadingMask, setIsDownloadingMask] = useState(false);
  const [isSavingAsset, setIsSavingAsset] = useState(false);
  const [assetSaved, setAssetSaved] = useState(false);
  const [hasEditedAlpha, setHasEditedAlpha] = useState(false);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [processingMs, setProcessingMs] = useState<number | null>(null);
  const [jobProgress, setJobProgress] = useState<{
    stage: string;
    progress: number;
    elapsed: number;
    eta: number;
    queuePosition: number;
  } | null>(null);
  const [estimatedSec, setEstimatedSec] = useState<number | null>(null);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [qualityWarning, setQualityWarning] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => () => {
    if (generatedBackgroundRef.current) URL.revokeObjectURL(generatedBackgroundRef.current);
  }, []);

  useEffect(() => {
    setAssetSaved(false);
  }, [file?.name, resultUrl, backdropMode, generatedBackgroundUrl]);

  const replaceGeneratedBackground = (url: string | null) => {
    if (generatedBackgroundRef.current) URL.revokeObjectURL(generatedBackgroundRef.current);
    generatedBackgroundRef.current = url;
    setGeneratedBackgroundUrl(url);
  };

  const generateBackground = async () => {
    const generationSeq = ++backgroundGenerationSeqRef.current;
    const prompt = backgroundPrompt.trim();
    if (!resultUrl) {
      setErrorMsg("Remove the photo background first, then generate a replacement.");
      return;
    }
    if (prompt.length < 2) {
      setErrorMsg("Describe the background you want, such as “sunset beach at golden hour”.");
      return;
    }
    if (!isUnlimited && credits <= 0) {
      setErrorMsg("Daily free credits exhausted.");
      return;
    }

    const sourceW = dimensions?.w ?? 1024;
    const sourceH = dimensions?.h ?? 1024;
    const scale = Math.min(1, 1280 / Math.max(sourceW, sourceH));
    const width = Math.max(512, Math.round((sourceW * scale) / 64) * 64);
    const height = Math.max(512, Math.round((sourceH * scale) / 64) * 64);
    setIsGeneratingBackground(true);
    setErrorMsg(null);
    try {
      const formData = new FormData();
      formData.append("prompt", prompt);
      formData.append("style", "photorealistic");
      formData.append("width", String(width));
      formData.append("height", String(height));
      const supabase = getSupabaseClient();
      const { data: sessionData } = supabase ? await supabase.auth.getSession() : { data: { session: null } };
      const accessToken = sessionData.session?.access_token;
      const response = await fetchWithBackendWakeup("/api/v1/generate-background", {
        method: "POST",
        body: formData,
        ...(accessToken ? { headers: { Authorization: `Bearer ${accessToken}` } } : {}),
      });
      if (!response.ok) {
        const error = await response.json().catch(() => null);
        throw new Error(error?.detail || "Could not generate this background. Please try again.");
      }
      const { job_id: jobId } = await response.json();
      if (!jobId) throw new Error("The background-generation job was not created.");

      let consecutivePollFailures = 0;
      let completed = false;
      for (let attempt = 0; attempt < 120; attempt++) {
        let statusResponse: Response | null = null;
        try {
          statusResponse = await fetch(`${API_BASE}/api/v1/generate-background/jobs/${jobId}`, {
            cache: "no-store",
          });
        } catch {
          statusResponse = null;
        }
        if (!statusResponse || statusResponse.status >= 500) {
          consecutivePollFailures += 1;
          if (consecutivePollFailures > 5) {
            throw new Error("Lost connection while waiting for the AI background. Please try again.");
          }
          await new Promise((resolve) => window.setTimeout(resolve, 1500));
          continue;
        }
        if (statusResponse.status === 404) {
          throw new Error("The background-generation job expired. Please generate it again.");
        }
        if (!statusResponse.ok) {
          throw new Error("Could not read background-generation progress. Please retry.");
        }

        consecutivePollFailures = 0;
        const status = await statusResponse.json();
        setBackgroundGenerationStage(
          status.status === "queued"
            ? `Waiting in queue${status.queue_position ? ` (${status.queue_position})` : ""}`
            : "Creating your background…"
        );
        if (status.status === "error") {
          throw new Error(status.error || "Background generation failed. Please try again.");
        }
        if (status.status === "complete") {
          const imageResponse = await fetch(`${API_BASE}/api/v1/generate-background/jobs/${jobId}/result`, {
            cache: "no-store",
          });
          if (!imageResponse.ok) {
            throw new Error("The generated background could not be downloaded. Please retry.");
          }
          const nextUrl = URL.createObjectURL(await imageResponse.blob());
          consumeCredit();
          if (generationSeq !== backgroundGenerationSeqRef.current) {
            URL.revokeObjectURL(nextUrl);
            completed = true;
            break;
          }
          replaceGeneratedBackground(nextUrl);
          setBackdropMode("image");
          completed = true;
          break;
        }
        await new Promise((resolve) => window.setTimeout(resolve, 1000));
      }
      if (!completed) throw new Error("Background generation took too long. Please try again.");
    } catch (error) {
      if (generationSeq === backgroundGenerationSeqRef.current) {
        setErrorMsg(error instanceof Error ? error.message : "Could not generate this background.");
      }
    } finally {
      setIsGeneratingBackground(false);
      setBackgroundGenerationStage("Starting background generation");
    }
  };

  const activeStage = stages.find((s) => s.id === tier) ?? FALLBACK_STAGES[3];
  const stageFeatures = activeStage.features;

  const findUpgradeStageForFeature = useCallback(
    (feature: keyof StageFeatures): BgStage => {
      const idx = stages.findIndex((s) => s.id === tier);
      const after = stages.slice(idx + 1).find((s) => Boolean(s.features?.[feature]));
      if (after) return after;
      return stages.find((s) => Boolean(s.features?.[feature])) ?? FALLBACK_STAGES[3];
    },
    [stages, tier]
  );

  const findUpgradeStageForFormat = useCallback(
    (fmt: ExportFormat): BgStage => {
      const idx = stages.findIndex((s) => s.id === tier);
      const after = stages.slice(idx + 1).find((s) => s.features?.formats?.includes(fmt));
      if (after) return after;
      return stages.find((s) => s.features?.formats?.includes(fmt)) ?? FALLBACK_STAGES[3];
    },
    [stages, tier]
  );

  useEffect(() => {
    if (!stageFeatures.erase_restore && studioView === "brush") {
      setStudioView("compare");
    }
    if (!stageFeatures.formats.includes(exportFormat)) {
      setExportFormat("png");
    }
  }, [stageFeatures, studioView, exportFormat]);

  useEffect(() => {
    setErrorMsg(null);
  }, [tier]);

  useEffect(() => {
    fetch(`${API_BASE}/health`).catch(() => {});
    fetch(`${API_BASE}/api/bg/stages`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (Array.isArray(data) && data.length > 0) {
          setStages(data);
        }
      })
      .catch(() => {});
    try {
      const raw = window.localStorage.getItem(PRESETS_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) setSavedPresets(parsed);
      }
    } catch {
      // ignore localStorage read failure
    }
  }, []);

  useEffect(() => {
    if (!dimensions) return;
    const query = new URLSearchParams({
      width: String(dimensions.w),
      height: String(dimensions.h),
      tier,
    });
    fetch(`${API_BASE}/api/bg/estimate?${query}`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => setEstimatedSec(Number.isFinite(data?.estimated_seconds) ? data.estimated_seconds : null))
      .catch(() => setEstimatedSec(null));
  }, [dimensions, tier]);

  useEffect(() => {
    batchItemsRef.current = batchItems;
  }, [batchItems]);

  useEffect(() => () => {
    batchItemsRef.current.forEach((item) => {
      if (item.resultUrl) URL.revokeObjectURL(item.resultUrl);
      if (item.thumbUrl) URL.revokeObjectURL(item.thumbUrl);
    });
  }, []);

  useEffect(() => {
    const incoming = consumePendingFile();
    if (incoming?.mode === "cutout") handleOpenSavedCutout(incoming.file);
    else if (incoming) handleSelectedFile(incoming.file);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!isProcessing) {
      setElapsedSec(0);
      return;
    }
    const timer = setInterval(() => {
      setElapsedSec((s) => s + 1);
    }, 1000);
    return () => clearInterval(timer);
  }, [isProcessing]);

  const executeRemoval = useCallback(
    async (targetFile: File) => {
      if (credits <= 0) {
        setErrorMsg("You have used all daily free credits. They reset tomorrow.");
        return;
      }

      setIsProcessing(true);
      const processedEdgeSettings = JSON.stringify({
        tier,
        feather: stageFeatures.edge_sliders ? feather : 0,
        smooth: stageFeatures.edge_sliders ? smooth : 0,
        shiftEdge: stageFeatures.edge_sliders ? shiftEdge : 0,
      });
      setErrorMsg(null);
      setJobProgress({ stage: "Uploading image", progress: 1, elapsed: 0, eta: estimatedSec ?? 0, queuePosition: 0 });

      try {
        const uploadFile = await prepareUploadImage(targetFile);
        const formData = new FormData();
        formData.append("file", uploadFile);
        formData.append("tier", tier);
        formData.append("bg_color", bgColor);
        if (stageFeatures.edge_sliders) {
          formData.append("feather", String(feather));
          formData.append("smooth", String(smooth));
          formData.append("shift_edge", String(shiftEdge));
        }
        if (stageFeatures.hair_detail) {
          formData.append("hair_detail", String(hairDetail));
        }
        if (stageFeatures.keep_icc) {
          formData.append("keep_icc", String(keepIcc));
        }

        const supabase = getSupabaseClient();
        const { data: sessionData } = supabase ? await supabase.auth.getSession() : { data: { session: null } };
        const accessToken = sessionData.session?.access_token;

        const response = await fetchWithBackendWakeup("/api/bg/process", {
          method: "POST",
          body: formData,
          ...(accessToken ? { headers: { Authorization: `Bearer ${accessToken}` } } : {}),
        });

        if (!response.ok) {
          let detail = "Failed to process image.";
          try {
            const errJson = await response.json();
            if (errJson?.detail || errJson?.error) {
              detail = errJson.detail || errJson.error;
            }
          } catch {
            // fallback
          }
          throw new Error(detail);
        }

        const { job_id: jobId } = await response.json();
        if (!jobId) throw new Error("The background-removal job was not created.");
        setActiveJobId(jobId);
        let previewUrl: string | null = null;
        let previewLoaded = false;
        let consecutivePollFailures = 0;

        while (true) {
          let statusResponse: Response | null = null;
          try {
            statusResponse = await fetch(`${API_BASE}/api/bg/jobs/${jobId}`, { cache: "no-store" });
          } catch {
            statusResponse = null;
          }

          if (
            !statusResponse ||
            statusResponse.status === 408 ||
            statusResponse.status === 502 ||
            statusResponse.status === 503 ||
            statusResponse.status === 504
          ) {
            consecutivePollFailures += 1;
            if (consecutivePollFailures <= 5) {
              await new Promise((resolve) => window.setTimeout(resolve, 1500));
              continue;
            }
            throw new Error("Lost connection while waiting for background removal. Please try again.");
          }

          if (statusResponse.status === 404) {
            throw new Error(
              "The background-removal job is no longer available on the AI server. The server may have restarted during processing or the backend may be running more than one instance. Check the Cloud Run logs for memory-limit errors, then retry. Keep the backend at one instance while jobs are stored in memory."
            );
          }
          if (!statusResponse.ok) {
            throw new Error("Could not read background-removal progress. Please retry.");
          }

          consecutivePollFailures = 0;
          const status = await statusResponse.json();
          setJobProgress({
            stage: status.stage || "Processing",
            progress: Number(status.progress) || 0,
            elapsed: Number(status.elapsed) || 0,
            eta: Number(status.eta) || 0,
            queuePosition: Number(status.queue_position) || 0,
          });

          if (status.preview_ready && !previewLoaded) {
            const previewResponse = await fetch(`${API_BASE}/api/bg/jobs/${jobId}/result?variant=preview`).catch(() => null);
            if (previewResponse?.ok) {
              const previewBlob = await previewResponse.blob();
              previewUrl = URL.createObjectURL(previewBlob);
              setResultUrl(previewUrl);
              setTierUsed(stageLabel("balanced"));
              setQualityWarning(`Showing a Standard preview while ${tier === "pro" ? "Studio" : "Max"} quality is refined.`);
              previewLoaded = true;
            }
          }

          if (status.status === "error") throw new Error(status.error || "Background removal failed.");
          if (status.status === "cancelled") throw new Error("Background removal cancelled.");
          if (status.status === "complete") {
            let resultResponse: Response | null = null;
            for (let attempt = 0; attempt < 3; attempt++) {
              resultResponse = await fetch(`${API_BASE}/api/bg/jobs/${jobId}/result?variant=final`).catch(() => null);
              if (resultResponse?.ok) break;
              if (attempt < 2) await new Promise((resolve) => window.setTimeout(resolve, 1200));
            }
            if (!resultResponse || !resultResponse.ok) {
              throw new Error("The finished cutout could not be downloaded. Please retry.");
            }
            const serverWarning = resultResponse.headers.get("X-Quality-Warning");
            const usedTier = resultResponse.headers.get("X-Tier-Used");
            const usedModel = resultResponse.headers.get("X-Model-Used");
            setTierUsed(
              usedTier
                ? `${stageLabel(usedTier)}${usedModel ? ` · ${usedModel}` : ""}`
                : usedModel
            );
            if (serverWarning) setQualityWarning(serverWarning);
            else if (dimensions && Math.min(dimensions.w, dimensions.h) < 300) {
              setQualityWarning(`Low resolution input (${dimensions.w}×${dimensions.h}px). For sharpest cutouts, use an image at least 600px on its shortest side.`);
            } else setQualityWarning(null);
            const msHeader = resultResponse.headers.get("X-Processing-Ms");
            if (msHeader) setProcessingMs(Number(msHeader));
            const url = URL.createObjectURL(await resultResponse.blob());
            if (previewUrl) URL.revokeObjectURL(previewUrl);
            setErrorMsg(null);
            setResultUrl(url);
            processedEdgeSettingsRef.current = processedEdgeSettings;
            setHasEditedAlpha(false);
            consumeCredit();
            break;
          }
          await new Promise((resolve) => window.setTimeout(resolve, 700));
        }
      } catch (err) {
        const msg =
          err instanceof Error ? err.message : "Could not reach the AI server.";
        if (msg.toLowerCase().includes("failed to fetch")) {
          setErrorMsg(
            "Connection to the AI server was interrupted while sending or fetching the image. Please retry in a moment."
          );
        } else {
          setErrorMsg(msg);
        }
      } finally {
        setActiveJobId(null);
        setIsProcessing(false);
        setJobProgress(null);
      }
    },
    [
      credits,
      tier,
      bgColor,
      feather,
      smooth,
      shiftEdge,
      hairDetail,
      keepIcc,
      stageFeatures.edge_sliders,
      stageFeatures.hair_detail,
      stageFeatures.keep_icc,
      dimensions,
      estimatedSec,
      consumeCredit,
    ]
  );

  const cancelRemoval = useCallback(async () => {
    if (!activeJobId) return;
    await fetch(`${API_BASE}/api/bg/jobs/${activeJobId}/cancel`, { method: "POST" }).catch(() => {});
  }, [activeJobId]);

  const handleSelectedFile = useCallback(
    (selected: File) => {
      backgroundGenerationSeqRef.current += 1;
      setErrorMsg(null);
      if (generatedBackgroundRef.current) URL.revokeObjectURL(generatedBackgroundRef.current);
      generatedBackgroundRef.current = null;
      setGeneratedBackgroundUrl(null);
      setBackgroundPrompt("");
      setBackdropMode("transparent");
      setQualityWarning(null);
      setSuggestedNote(null);
      setResultUrl(null);
      processedEdgeSettingsRef.current = null;
      setHasEditedAlpha(false);
      setProcessingMs(null);
      if (maskCacheRef.current) {
        URL.revokeObjectURL(maskCacheRef.current.url);
        maskCacheRef.current = null;
      }
      if (solidCacheRef.current.size > 0) {
        solidCacheRef.current.forEach((cachedUrl) => URL.revokeObjectURL(cachedUrl));
        solidCacheRef.current.clear();
      }
      setStudioView("compare");

      if (!isImageFile(selected)) {
        setErrorMsg("Unsupported format. Please upload a valid image file.");
        return;
      }

      if (selected.size > MAX_BYTES) {
        setErrorMsg("File is larger than 100 MB. Please choose a smaller image.");
        return;
      }

      const objectUrl = URL.createObjectURL(selected);
      const probe = new Image();
      probe.onload = () => {
        const w = probe.naturalWidth;
        const h = probe.naturalHeight;
        setDimensions({ w, h });
        if (Math.min(w, h) < 300) {
          setQualityWarning(
            `Low resolution input (${w}×${h}px). For sharpest cutouts, use an image at least 600px on its shortest side.`
          );
        }
      };
      probe.src = objectUrl;

      setFile(selected);
      setOriginalUrl(objectUrl);

      const seq = ++suggestSeqRef.current;
      void (async () => {
        try {
          const suggestFile = await prepareUploadImage(selected, 1024);
          const fd = new FormData();
          fd.append("file", suggestFile);
          const res = await fetch(`${API_BASE}/api/bg/suggest`, {
            method: "POST",
            body: fd,
          });
          if (!res.ok) return;
          const data = (await res.json()) as {
            suggested_tier?: BgTier;
            reason?: string;
          };
          if (suggestSeqRef.current !== seq || !data?.suggested_tier) return;
          const valid = stages.some((s) => s.id === data.suggested_tier);
          if (!valid) return;
          const stageName =
            stages.find((s) => s.id === data.suggested_tier)?.name ??
            data.suggested_tier;
          setTier(data.suggested_tier);
          setSuggestedNote(
            `Suggested: ${stageName}${data.reason ? ` (${data.reason})` : ""}`
          );
        } catch {
          // keep current stage on suggestion failure
        }
      })();
    },
    [stages]
  );

  const handleOpenSavedCutout = useCallback((savedFile: File) => {
    if (!isImageFile(savedFile) || savedFile.size > MAX_BYTES) {
      setErrorMsg("This saved asset cannot be opened as an image.");
      return;
    }
    const objectUrl = URL.createObjectURL(savedFile);
    const probe = new Image();
    probe.onload = () => setDimensions({ w: probe.naturalWidth, h: probe.naturalHeight });
    probe.onerror = () => setErrorMsg("Could not open this saved image.");
    probe.src = objectUrl;
    setFile(savedFile);
    setOriginalUrl(objectUrl);
    setResultUrl(objectUrl);
    setBackdropMode("transparent");
    setGeneratedBackgroundUrl(null);
    setBackgroundPrompt("");
    setStudioView("brush");
    setHasEditedAlpha(true);
    setTierUsed("Saved asset");
    setErrorMsg(null);
    setQualityWarning(null);
  }, []);

  const handleSampleClick = async (sample: (typeof SAMPLES)[number]) => {
    try {
      const sampleFile = await svgToPngFile(sample.svg, `${sample.id}-sample.png`);
      handleSelectedFile(sampleFile);
    } catch {
      setErrorMsg("Could not load sample image.");
    }
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);
    const dropped = e.dataTransfer.files?.[0];
    if (dropped) handleSelectedFile(dropped);
  };

  const runRemoval = () => {
    if (file) void executeRemoval(file);
  };

  const selectBatchFiles = (files: FileList | null) => {
    if (!files?.length) return;
    const selected = Array.from(files);
    const batchMax = stageFeatures.batch_max;
    if (selected.length > batchMax) {
      setErrorMsg(`Choose up to ${batchMax} images per batch in ${activeStage.name}.`);
      return;
    }

    const valid: BatchItem[] = [];
    const rejected: string[] = [];
    selected.forEach((selectedFile, index) => {
      if (!isImageFile(selectedFile)) {
        rejected.push(`${selectedFile.name}: unsupported file type`);
      } else if (selectedFile.size > MAX_BYTES) {
        rejected.push(`${selectedFile.name}: larger than 100 MB`);
      } else {
        valid.push({
          id: `${selectedFile.name}-${selectedFile.lastModified}-${index}`,
          file: selectedFile,
          thumbUrl: URL.createObjectURL(selectedFile),
          status: "queued",
        });
      }
    });

    batchItemsRef.current.forEach((item) => {
      if (item.resultUrl) URL.revokeObjectURL(item.resultUrl);
      if (item.thumbUrl) URL.revokeObjectURL(item.thumbUrl);
    });
    batchItemsRef.current = valid;
    setBatchItems(valid);
    setErrorMsg(rejected.length ? `Skipped ${rejected.join("; ")}.` : null);
  };

  const processBatchItem = async (item: BatchItem) => {
    setBatchItems((items) => items.map((current) =>
      current.id === item.id ? { ...current, status: "processing", error: undefined } : current
    ));
    const maxRetries = 2;
    try {
      const uploadFile = await prepareUploadImage(item.file);
      let lastError = "Could not process this image.";

      for (let attempt = 0; attempt <= maxRetries; attempt++) {
        const formData = new FormData();
        formData.append("file", uploadFile);
        formData.append("tier", tier);
        formData.append("export_format", "png");
        formData.append("bg_color", bgColor);
        formData.append("batch_size", String(batchItems.length));
        if (stageFeatures.edge_sliders) {
          formData.append("feather", String(feather));
          formData.append("smooth", String(smooth));
          formData.append("shift_edge", String(shiftEdge));
        }
        if (stageFeatures.hair_detail) {
          formData.append("hair_detail", String(hairDetail));
        }
        if (stageFeatures.drop_shadow && dropShadowEnabled) {
          formData.append("drop_shadow", "true");
          formData.append("shadow_opacity", String(shadowOpacity));
          formData.append("shadow_blur", String(shadowBlur));
          formData.append("shadow_offset_y", String(shadowOffsetY));
        }
        if (stageFeatures.ecommerce_preset && ecommerceEnabled) {
          formData.append("ecommerce", "true");
          formData.append("ecommerce_size", String(ecommerceSize));
          formData.append("ecommerce_padding", String(ecommercePadding));
          formData.append("ecommerce_bg", ecommerceBg);
        }
        if (stageFeatures.keep_icc) {
          formData.append("keep_icc", String(keepIcc));
        }

        const controller = new AbortController();
        const timeoutId = window.setTimeout(() => controller.abort(), 120_000);
        try {
          const response = await fetch(`${API_BASE}/api/v1/remove-background`, {
            method: "POST",
            body: formData,
            signal: controller.signal,
            headers: await getBackgroundAuthHeaders(),
          });
          window.clearTimeout(timeoutId);

          if ((response.status === 429 || response.status === 503) && attempt < maxRetries) {
            lastError = `Server busy (HTTP ${response.status})`;
            await new Promise((r) => setTimeout(r, 1500 * (attempt + 1)));
            continue;
          }

          if (!response.ok) {
            const body = await response.json().catch(() => null);
            throw new Error(body?.detail || `Could not process this image (HTTP ${response.status}).`);
          }

          const serverWarning = response.headers.get("X-Quality-Warning");
          const resolvedTier = response.headers.get("X-Tier-Used");
          if (resolvedTier && resolvedTier !== tier) {
            setQualityWarning(
              serverWarning ||
                `${stageLabel(tier)} was unavailable for this image; ${stageLabel(resolvedTier)} was used instead.`
            );
          } else if (serverWarning) {
            setQualityWarning(serverWarning);
          }

          const resultUrl = URL.createObjectURL(await response.blob());
          consumeCredit();
          setBatchItems((items) => items.map((current) =>
            current.id === item.id
              ? { ...current, status: "success", resultUrl, error: undefined }
              : current
          ));
          return;
        } catch (err) {
          window.clearTimeout(timeoutId);
          const isTimeout = err instanceof DOMException && err.name === "AbortError";
          lastError = isTimeout
            ? "Request timed out."
            : err instanceof Error
            ? err.message
            : "Could not process this image.";
          if (isTimeout && attempt < maxRetries) {
            await new Promise((r) => setTimeout(r, 1500 * (attempt + 1)));
            continue;
          }
          if (!isTimeout) {
            throw new Error(lastError);
          }
        }
      }
      throw new Error(lastError);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not process this image.";
      setBatchItems((items) => items.map((current) =>
        current.id === item.id ? { ...current, status: "failed", error: message } : current
      ));
    }
  };

  const runBatch = async (itemsToProcess: BatchItem[]) => {
    if (!itemsToProcess.length || isBatchProcessing) return;
    if (credits < itemsToProcess.length) {
      setErrorMsg(`This batch needs ${itemsToProcess.length} credits, but you have ${credits}. Remove some images or try again after your credits reset.`);
      return;
    }
    setErrorMsg(null);
    setIsBatchProcessing(true);
    for (const item of itemsToProcess) await processBatchItem(item);
    setIsBatchProcessing(false);
  };

  const retryBatchItem = (item: BatchItem) => {
    if (credits < 1) {
      setErrorMsg("You need at least 1 credit to retry this image. Credits reset tomorrow.");
      return;
    }
    setErrorMsg(null);
    setIsBatchProcessing(true);
    void processBatchItem(item).finally(() => setIsBatchProcessing(false));
  };

  const downloadBatchItem = (item: BatchItem) => {
    if (!item.resultUrl) return;
    const link = document.createElement("a");
    link.href = item.resultUrl;
    link.download = `${item.file.name.replace(/\.[^/.]+$/, "")}-zenvyra-cutout.png`;
    link.click();
  };

  const downloadBatchZip = async () => {
    const completed = batchItems.filter((item) => item.status === "success");
    if (!completed.length) return;
    try {
      const usedNames = new Map<string, number>();
      const suffix = backdropMode === "color" ? getBgColorSlug(bgColor) : "cutout";
      const entries: { name: string; data: Blob }[] = [];

      // Sequential processing / assembly — never fire parallel server requests
      for (const item of completed) {
        const base = item.file.name.replace(/\.[^/.]+$/, "") || "image";
        const count = usedNames.get(base) ?? 0;
        usedNames.set(base, count + 1);
        const filename = count === 0 ? `${base}-${suffix}.png` : `${base}-${count + 1}-${suffix}.png`;

        let blob: Blob;
        if (item.resultUrl) {
          if (backdropMode === "color") {
            blob = await compositeCutoutOnBg(item.resultUrl, bgColor);
          } else {
            blob = await fetch(item.resultUrl).then((r) => r.blob());
          }
        } else {
          const uploadFile = await prepareUploadImage(item.file);
          const fd = new FormData();
          fd.append("file", uploadFile);
          fd.append("tier", tier);
          fd.append("export_format", backdropMode === "color" ? "png_flat" : "png");
          fd.append("bg_color", bgColor);
          if (stageFeatures.edge_sliders) {
            fd.append("feather", String(feather));
            fd.append("smooth", String(smooth));
            fd.append("shift_edge", String(shiftEdge));
          }
          const resp = await fetch(`${API_BASE}/api/v1/remove-background`, {
            method: "POST",
            body: fd,
            headers: await getBackgroundAuthHeaders(),
          });
          if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
          blob = await resp.blob();
          consumeCredit();
        }
        entries.push({ name: filename, data: blob });
      }

      const zip = await createZip(entries);
      const zipUrl = URL.createObjectURL(zip);
      const link = document.createElement("a");
      link.href = zipUrl;
      link.download = "zenvyra-background-removal.zip";
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(zipUrl), 1000);
    } catch {
      setErrorMsg("Could not create the ZIP. You can still download each result separately.");
    }
  };

  const buildServerExportKey = (targetFmt: string) =>
    JSON.stringify({
      f: file ? `${file.name}-${file.size}-${file.lastModified}` : "",
      tier,
      targetFmt,
      backdropMode,
      bgColor,
      feather: stageFeatures.edge_sliders ? feather : 0,
      smooth: stageFeatures.edge_sliders ? smooth : 0,
      shiftEdge: stageFeatures.edge_sliders ? shiftEdge : 0,
      hairDetail: stageFeatures.hair_detail ? hairDetail : null,
      activeShadow: stageFeatures.drop_shadow && dropShadowEnabled,
      shadowOpacity,
      shadowBlur,
      shadowOffsetY,
      activeEcommerce: stageFeatures.ecommerce_preset && ecommerceEnabled,
      ecommerceSize,
      ecommercePadding,
      ecommerceBg,
      keepIcc: stageFeatures.keep_icc ? keepIcc : false,
    });

  const downloadFromServer = async (
    targetFmt: "png" | "png_flat" | "jpg" | "webp" | "tiff",
    downloadFilename: string
  ) => {
    if (!file) return;
    const cacheKey = buildServerExportKey(targetFmt);
    const cached = solidCacheRef.current.get(cacheKey);
    if (cached) {
      const a = document.createElement("a");
      a.href = cached;
      a.download = downloadFilename;
      a.click();
      return;
    }

    const activeShadow = stageFeatures.drop_shadow && dropShadowEnabled;
    const activeEcommerce = stageFeatures.ecommerce_preset && ecommerceEnabled;
    setIsDownloadingBg(true);
    setErrorMsg(null);
    try {
      const uploadFile = await prepareUploadImage(file);
      const formData = new FormData();
      formData.append("file", uploadFile);
      formData.append("tier", tier);
      formData.append("export_format", targetFmt);
      formData.append("bg_color", bgColor);
      formData.append(
        "composite_bg",
        String(
          targetFmt === "png_flat" ||
            targetFmt === "jpg" ||
            backdropMode === "color" ||
            (activeEcommerce && ecommerceBg !== "transparent")
        )
      );
      if (stageFeatures.edge_sliders) {
        formData.append("feather", String(feather));
        formData.append("smooth", String(smooth));
        formData.append("shift_edge", String(shiftEdge));
      }
      if (stageFeatures.hair_detail) {
        formData.append("hair_detail", String(hairDetail));
      }
      if (activeShadow) {
        formData.append("drop_shadow", "true");
        formData.append("shadow_opacity", String(shadowOpacity));
        formData.append("shadow_blur", String(shadowBlur));
        formData.append("shadow_offset_y", String(shadowOffsetY));
      }
      if (activeEcommerce) {
        formData.append("ecommerce", "true");
        formData.append("ecommerce_size", String(ecommerceSize));
        formData.append("ecommerce_padding", String(ecommercePadding));
        formData.append("ecommerce_bg", ecommerceBg);
      }
      if (stageFeatures.keep_icc) {
        formData.append("keep_icc", String(keepIcc));
      }

      const response = await fetchWithBackendWakeup("/api/v1/remove-background", {
        method: "POST",
        body: formData,
        headers: await getBackgroundAuthHeaders(),
      });
      if (!response.ok) {
        const errJson = await response.json().catch(() => null);
        throw new Error(errJson?.detail || "Could not export processed image.");
      }
      const blob = await response.blob();
      consumeCredit();
      const url = URL.createObjectURL(blob);
      solidCacheRef.current.set(cacheKey, url);
      const a = document.createElement("a");
      a.href = url;
      a.download = downloadFilename;
      a.click();
    } catch (err) {
      setErrorMsg(
        err instanceof Error ? err.message : "Could not export processed image."
      );
    } finally {
      setIsDownloadingBg(false);
    }
  };

  const handleDownload = async (overrideFmt?: "png" | "png_flat" | "jpg" | "webp" | "tiff") => {
    if (!resultUrl || !file) return;
    const baseName = file.name.replace(/\.[^/.]+$/, "");
    const chosenFmt = overrideFmt ?? (backdropMode !== "transparent" && exportFormat === "png" ? "png_flat" : exportFormat);
    if (backdropMode === "image" && !generatedBackgroundUrl) {
      setErrorMsg("Generate an AI background before downloading this composite.");
      return;
    }
    if (backdropMode === "image" && chosenFmt === "tiff") {
      setErrorMsg("AI background composites can currently be downloaded as PNG, JPEG, or WebP.");
      return;
    }
    const activeShadow = stageFeatures.drop_shadow && dropShadowEnabled;
    const activeEcommerce = stageFeatures.ecommerce_preset && ecommerceEnabled;
    const currentEdgeSettings = JSON.stringify({
      tier,
      feather: stageFeatures.edge_sliders ? feather : 0,
      smooth: stageFeatures.edge_sliders ? smooth : 0,
      shiftEdge: stageFeatures.edge_sliders ? shiftEdge : 0,
    });
    const edgeSettingsChanged = processedEdgeSettingsRef.current !== currentEdgeSettings;
    const needsServerExport =
      backdropMode !== "image" && (chosenFmt !== "png" ||
      backdropMode === "color" ||
      activeShadow ||
      activeEcommerce ||
      edgeSettingsChanged);

    const ext = chosenFmt === "png_flat" ? "png" : chosenFmt;
    const filename =
      backdropMode === "image"
        ? `${baseName}-ai-background.${ext}`
        : backdropMode === "color" || chosenFmt === "jpg" || chosenFmt === "png_flat"
        ? `${baseName}-${getBgColorSlug(bgColor)}.${ext}`
        : `${baseName}-cutout.${ext}`;

    // Server-side full-resolution export when alpha wasn't manually edited
    if (!hasEditedAlpha && needsServerExport && outlinePx === 0 && !trimTransparent) {
      await downloadFromServer(chosenFmt, filename);
      return;
    }

    if (
      chosenFmt === "png" &&
      backdropMode === "transparent" &&
      !activeShadow &&
      !activeEcommerce &&
      outlinePx === 0 &&
      !trimTransparent
    ) {
      const a = document.createElement("a");
      a.href = resultUrl;
      a.download = `${baseName}-cutout.png`;
      a.click();
      return;
    }

    const fg = new Image();
    fg.crossOrigin = "anonymous";
    fg.onload = async () => {
      const canvas = document.createElement("canvas");
      canvas.width = fg.naturalWidth;
      canvas.height = fg.naturalHeight;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;

      if (backdropMode === "image" && generatedBackgroundUrl) {
        try {
          const bg = new Image();
          bg.crossOrigin = "anonymous";
          await new Promise<void>((resolve, reject) => {
            bg.onload = () => resolve();
            bg.onerror = () => reject(new Error("Could not load the generated background."));
            bg.src = generatedBackgroundUrl;
          });
          const coverScale = Math.max(canvas.width / bg.naturalWidth, canvas.height / bg.naturalHeight);
          const bgWidth = bg.naturalWidth * coverScale;
          const bgHeight = bg.naturalHeight * coverScale;
          ctx.drawImage(bg, (canvas.width - bgWidth) / 2, (canvas.height - bgHeight) / 2, bgWidth, bgHeight);
        } catch (error) {
          setErrorMsg(error instanceof Error ? error.message : "Could not load the generated background.");
          return;
        }
      }

      if (
        backdropMode === "color" ||
        (backdropMode !== "image" && (chosenFmt === "jpg" || chosenFmt === "png_flat"))
      ) {
        ctx.fillStyle = bgColor;
        ctx.fillRect(0, 0, canvas.width, canvas.height);
      }

      const scaleUnit = Math.max(1, Math.max(canvas.width, canvas.height) / 1000);
      if (activeShadow) {
        ctx.save();
        ctx.shadowColor = `rgba(0,0,0,${(shadowOpacity / 100).toFixed(2)})`;
        ctx.shadowBlur = shadowBlur * scaleUnit;
        ctx.shadowOffsetX = 0;
        ctx.shadowOffsetY = shadowOffsetY * scaleUnit;
        ctx.drawImage(fg, 0, 0);
        ctx.restore();
      }

      if (outlinePx > 0) {
        const tint = document.createElement("canvas");
        tint.width = canvas.width;
        tint.height = canvas.height;
        const tctx = tint.getContext("2d");
        if (tctx) {
          tctx.drawImage(fg, 0, 0);
          tctx.globalCompositeOperation = "source-in";
          tctx.fillStyle = outlineColor;
          tctx.fillRect(0, 0, tint.width, tint.height);
          const radius = outlinePx * scaleUnit;
          const steps = 16;
          for (let i = 0; i < steps; i++) {
            const ang = (i / steps) * Math.PI * 2;
            ctx.drawImage(tint, Math.cos(ang) * radius, Math.sin(ang) * radius);
          }
        }
      }

      ctx.drawImage(fg, 0, 0);

      let outCanvas = canvas;
      if (trimTransparent && backdropMode === "transparent" && chosenFmt === "png") {
        const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
        let minX = canvas.width;
        let minY = canvas.height;
        let maxX = -1;
        let maxY = -1;
        for (let y = 0; y < canvas.height; y++) {
          const row = y * canvas.width * 4;
          for (let x = 0; x < canvas.width; x++) {
            if (imgData[row + x * 4 + 3] > 8) {
              if (x < minX) minX = x;
              if (x > maxX) maxX = x;
              if (y < minY) minY = y;
              if (y > maxY) maxY = y;
            }
          }
        }
        if (maxX >= minX && maxY >= minY) {
          const pad = Math.round(8 * scaleUnit);
          const sx = Math.max(0, minX - pad);
          const sy = Math.max(0, minY - pad);
          const sw = Math.min(canvas.width - sx, maxX - minX + 1 + pad * 2);
          const sh = Math.min(canvas.height - sy, maxY - minY + 1 + pad * 2);
          const trimmed = document.createElement("canvas");
          trimmed.width = sw;
          trimmed.height = sh;
          trimmed.getContext("2d")?.drawImage(canvas, sx, sy, sw, sh, 0, 0, sw, sh);
          outCanvas = trimmed;
        }
      }

      const mime = chosenFmt === "jpg" ? "image/jpeg" : chosenFmt === "webp" ? "image/webp" : "image/png";
      outCanvas.toBlob(
        (blob) => {
          if (!blob) return;
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url;
          a.download = filename;
          a.click();
          URL.revokeObjectURL(url);
        },
        mime,
        0.96
      );
    };
    fg.src = resultUrl;
  };

  const handleSaveToLibrary = async () => {
    if (!resultUrl || !file || isSavingAsset) return;
    if (backdropMode === "image" && !generatedBackgroundUrl) {
      setErrorMsg("Generate an AI background before saving this composite.");
      return;
    }
    setIsSavingAsset(true);
    setAssetSaved(false);
    setErrorMsg(null);
    try {
      let imageBlob: Blob;
      const assetType = backdropMode === "transparent" ? "cutout" : "composite";
      if (assetType === "cutout") {
        const response = await fetch(resultUrl);
        if (!response.ok) throw new Error("Could not read the finished cutout.");
        imageBlob = await response.blob();
      } else {
        const foreground = await new Promise<HTMLImageElement>((resolve, reject) => {
          const image = new Image();
          image.onload = () => resolve(image);
          image.onerror = () => reject(new Error("Could not read the finished cutout."));
          image.src = resultUrl;
        });
        const canvas = document.createElement("canvas");
        canvas.width = foreground.naturalWidth;
        canvas.height = foreground.naturalHeight;
        const context = canvas.getContext("2d");
        if (!context) throw new Error("Could not prepare the composite for saving.");
        if (backdropMode === "color") {
          context.fillStyle = bgColor;
          context.fillRect(0, 0, canvas.width, canvas.height);
        } else if (generatedBackgroundUrl) {
          const background = await new Promise<HTMLImageElement>((resolve, reject) => {
            const image = new Image();
            image.onload = () => resolve(image);
            image.onerror = () => reject(new Error("Could not load the generated background."));
            image.src = generatedBackgroundUrl;
          });
          const scale = Math.max(canvas.width / background.naturalWidth, canvas.height / background.naturalHeight);
          const width = background.naturalWidth * scale;
          const height = background.naturalHeight * scale;
          context.drawImage(background, (canvas.width - width) / 2, (canvas.height - height) / 2, width, height);
        }
        context.drawImage(foreground, 0, 0);
        imageBlob = await new Promise<Blob>((resolve, reject) => {
          canvas.toBlob((blob) => blob ? resolve(blob) : reject(new Error("Could not encode the composite.")), "image/png");
        });
      }

      const baseName = file.name.replace(/\.[^/.]+$/, "") || "zenvyra-image";
      const suffix = backdropMode === "image" ? "ai-background" : backdropMode === "color" ? "composite" : "cutout";
      const name = `${baseName}-${suffix}.png`;
      const thumbnail = await makeAssetThumbnail(imageBlob);
      await persistAsset({
        id: crypto.randomUUID(),
        name,
        savedAt: Date.now(),
        type: assetType,
        mimeType: imageBlob.type || "image/png",
        size: imageBlob.size,
        image: imageBlob,
        thumbnail,
        ...(backdropMode === "image" && backgroundPrompt.trim() ? { promptUsed: backgroundPrompt.trim() } : {}),
      });
      setAssetSaved(true);
    } catch (error) {
      setErrorMsg(error instanceof Error ? error.message : "Could not save this asset. Check available browser storage and retry.");
    } finally {
      setIsSavingAsset(false);
    }
  };

  const handleDownloadMask = async () => {
    if (!file) return;
    const baseName = file.name.replace(/\.[^/.]+$/, "");
    if (hasEditedAlpha && resultUrl) {
      setIsDownloadingMask(true);
      setErrorMsg(null);
      try {
        const fg = new Image();
        fg.crossOrigin = "anonymous";
        await new Promise<void>((resolve, reject) => {
          fg.onload = () => resolve();
          fg.onerror = () => reject(new Error("Failed to read edited cutout."));
          fg.src = resultUrl;
        });
        const canvas = document.createElement("canvas");
        canvas.width = fg.naturalWidth;
        canvas.height = fg.naturalHeight;
        const ctx = canvas.getContext("2d");
        if (!ctx) return;
        ctx.drawImage(fg, 0, 0);
        const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
        const px = imgData.data;
        for (let i = 0; i < px.length; i += 4) {
          const a = px[i + 3];
          px[i] = a;
          px[i + 1] = a;
          px[i + 2] = a;
          px[i + 3] = 255;
        }
        ctx.putImageData(imgData, 0, 0);
        const blob = await new Promise<Blob | null>((resolve) =>
          canvas.toBlob((b) => resolve(b), "image/png")
        );
        if (!blob) return;
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `${baseName}-zenvyra-mask.png`;
        a.click();
        URL.revokeObjectURL(url);
      } catch (err) {
        setErrorMsg(
          err instanceof Error ? err.message : "Could not export edited mask PNG."
        );
      } finally {
        setIsDownloadingMask(false);
      }
      return;
    }

    const cacheKey = `${file.name}-${file.size}-${file.lastModified}-${tier}-${feather}-${smooth}-${shiftEdge}`;
    if (maskCacheRef.current?.key === cacheKey) {
      const a = document.createElement("a");
      a.href = maskCacheRef.current.url;
      a.download = `${baseName}-zenvyra-mask.png`;
      a.click();
      return;
    }

    setIsDownloadingMask(true);
    setErrorMsg(null);
    try {
      const uploadFile = await prepareUploadImage(file);
      const formData = new FormData();
      formData.append("file", uploadFile);
      formData.append("tier", tier);
      formData.append("export_format", "mask");
      formData.append("feather", String(feather));
      formData.append("smooth", String(smooth));
      formData.append("shift_edge", String(shiftEdge));

      const response = await fetchWithBackendWakeup("/api/v1/remove-background", {
        method: "POST",
        body: formData,
        headers: await getBackgroundAuthHeaders(),
      });
      if (!response.ok) {
        const errJson = await response.json().catch(() => null);
        throw new Error(errJson?.detail || "Could not generate alpha mask.");
      }

      const blob = await response.blob();
      consumeCredit();
      const maskUrl = URL.createObjectURL(blob);
      if (maskCacheRef.current) {
        URL.revokeObjectURL(maskCacheRef.current.url);
      }
      maskCacheRef.current = { key: cacheKey, url: maskUrl };
      const a = document.createElement("a");
      a.href = maskUrl;
      a.download = `${baseName}-zenvyra-mask.png`;
      a.click();
    } catch (err) {
      setErrorMsg(
        err instanceof Error ? err.message : "Could not export mask PNG."
      );
    } finally {
      setIsDownloadingMask(false);
    }
  };

  const resetAll = () => {
    backgroundGenerationSeqRef.current += 1;
    setFile(null);
    setOriginalUrl(null);
    setResultUrl(null);
    setHasEditedAlpha(false);
    setDimensions(null);
    setQualityWarning(null);
    setErrorMsg(null);
    setProcessingMs(null);
    setTierUsed(null);
    setSuggestedNote(null);
    if (maskCacheRef.current) {
      URL.revokeObjectURL(maskCacheRef.current.url);
      maskCacheRef.current = null;
    }
    if (solidCacheRef.current.size > 0) {
      solidCacheRef.current.forEach((cachedUrl) => URL.revokeObjectURL(cachedUrl));
      solidCacheRef.current.clear();
    }
    setFeather(0);
    setSmooth(0);
    setShiftEdge(0);
    setHairDetail(100);
    setDropShadowEnabled(false);
    setShadowOpacity(25);
    setShadowBlur(30);
    setShadowOffsetY(12);
    setEcommerceEnabled(false);
    setEcommerceSize(2000);
    setEcommercePadding(8);
    setEcommerceBg("#ffffff");
    setKeepIcc(true);
    setOutlinePx(0);
    setTrimTransparent(false);
    replaceGeneratedBackground(null);
    setBackgroundPrompt("");
    setBackdropMode("transparent");
    setStudioView("compare");
  };

  const applyPhotoTypePreset = (id: PhotoTypeId) => {
    setPhotoType(id);
    if (id === "wedding") {
      setTier("portrait");
      setHairDetail(100);
      setKeepIcc(true);
    } else if (id === "ecommerce") {
      setTier("pro");
      setEcommerceEnabled(true);
      setEcommerceBg("#ffffff");
      setEcommerceSize(2000);
      setEcommercePadding(8);
      setDropShadowEnabled(true);
      setShadowOpacity(25);
      setShadowBlur(30);
      setShadowOffsetY(12);
      setBackdropMode("color");
      setBgColor("#ffffff");
    } else if (id === "jewellery") {
      setTier("pro");
      setFeather(0);
      setShiftEdge(0);
      setHairDetail(100);
    } else if (id === "pets") {
      setTier("pro");
      setHairDetail(100);
    } else if (id === "group") {
      setTier("pro");
      setBatchMode(false);
    } else if (id === "proof") {
      setTier("quick");
      setExportFormat("png");
    }
  };

  const handleSavePreset = () => {
    const clean = presetNameInput.trim() || `${activeStage.name} Preset`;
    const nextPreset: SavedBgPreset = {
      name: clean,
      tier,
      feather,
      smooth,
      shiftEdge,
      hairDetail,
      backdropMode,
      bgColor,
      dropShadowEnabled,
      shadowOpacity,
      shadowBlur,
      shadowOffsetY,
      ecommerceEnabled,
      ecommerceSize,
      ecommercePadding,
      ecommerceBg,
      exportFormat,
      keepIcc,
    };
    const nextList = [
      nextPreset,
      ...savedPresets.filter((p) => p.name !== clean),
    ].slice(0, 20);
    setSavedPresets(nextList);
    setSelectedPresetName(clean);
    setPresetNameInput("");
    try {
      window.localStorage.setItem(PRESETS_STORAGE_KEY, JSON.stringify(nextList));
    } catch {
      // ignore storage errors
    }
  };

  const handleLoadPreset = (name: string) => {
    setSelectedPresetName(name);
    const found = savedPresets.find((p) => p.name === name);
    if (!found) return;
    setTier(found.tier);
    setFeather(found.feather);
    setSmooth(found.smooth);
    setShiftEdge(found.shiftEdge);
    setHairDetail(found.hairDetail);
    setBackdropMode(found.backdropMode);
    setBgColor(found.bgColor);
    setDropShadowEnabled(found.dropShadowEnabled);
    setShadowOpacity(found.shadowOpacity);
    setShadowBlur(found.shadowBlur);
    setShadowOffsetY(found.shadowOffsetY);
    setEcommerceEnabled(found.ecommerceEnabled);
    setEcommerceSize(found.ecommerceSize);
    setEcommercePadding(found.ecommercePadding);
    setEcommerceBg(found.ecommerceBg);
    setExportFormat(found.exportFormat);
    setKeepIcc(found.keepIcc);
  };

  const previewFilterParts: string[] = [];
  if (outlinePx > 0) {
    const r = Math.max(1, +(outlinePx * 0.4).toFixed(1));
    previewFilterParts.push(
      `drop-shadow(0 0 ${r}px ${outlineColor}) drop-shadow(0 0 ${r}px ${outlineColor})`
    );
  }
  if (stageFeatures.drop_shadow && dropShadowEnabled) {
    previewFilterParts.push(
      `drop-shadow(0px ${Math.round(shadowOffsetY * 0.5)}px ${Math.round(
        shadowBlur * 0.45
      )}px rgba(0,0,0,${(shadowOpacity / 100).toFixed(2)}))`
    );
  }
  const activeAfterFilter = previewFilterParts.length
    ? previewFilterParts.join(" ")
    : undefined;

  const renderBackgroundControl = () => (
    <div className="space-y-2.5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
          <Palette className="h-3.5 w-3.5" />
          Background
        </div>
        {backdropMode === "color" && (
          <span className="font-mono text-[11px] text-zinc-500 dark:text-zinc-400">
            {bgColor.toLowerCase()}
          </span>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-1.5 text-xs">
        <button
          type="button"
          onClick={() => setBackdropMode("transparent")}
          className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium transition-colors ${
            backdropMode === "transparent"
              ? "border-violet-500 bg-violet-50 text-violet-700 dark:bg-violet-950/30 dark:text-violet-300"
              : "border-zinc-200 dark:border-zinc-700 hover:bg-zinc-50 dark:hover:bg-zinc-800"
          }`}
        >
          <span className="h-3.5 w-3.5 rounded border border-zinc-300 bg-checkerboard dark:border-zinc-600" />
          Transparent
        </button>

        {BG_PRESETS.map((preset) => {
          const active =
            backdropMode === "color" && bgColor.toLowerCase() === preset.hex;
          return (
            <button
              key={preset.id}
              type="button"
              onClick={() => {
                setBackdropMode("color");
                setBgColor(preset.hex);
              }}
              aria-label={`Set background to ${preset.label} (${preset.hex})`}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium transition-colors ${
                active
                  ? "border-violet-500 bg-violet-50 text-violet-700 dark:bg-violet-950/30 dark:text-violet-300"
                  : "border-zinc-200 dark:border-zinc-700 hover:bg-zinc-50 dark:hover:bg-zinc-800"
              }`}
            >
              <span
                className="h-3.5 w-3.5 rounded-full border border-zinc-300 dark:border-zinc-600"
                style={{ backgroundColor: preset.hex }}
              />
              {preset.label}
            </button>
          );
        })}

        <label className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 dark:border-zinc-700 px-2 py-1 cursor-pointer hover:bg-zinc-50 dark:hover:bg-zinc-800">
          <input
            type="color"
            value={bgColor}
            onChange={(e) => {
              setBackdropMode("color");
              setBgColor(e.target.value);
            }}
            aria-label="Custom background colour"
            title="Custom colour"
            className="h-4 w-5 cursor-pointer rounded border-0 bg-transparent p-0"
          />
          <span>Custom</span>
        </label>

        <button
          type="button"
          onClick={() => setBackdropMode("image")}
          disabled={batchMode}
          aria-pressed={backdropMode === "image"}
          className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
            backdropMode === "image"
              ? "border-violet-500 bg-violet-50 text-violet-700 dark:bg-violet-950/30 dark:text-violet-300"
              : "border-zinc-200 dark:border-zinc-700 hover:bg-zinc-50 dark:hover:bg-zinc-800"
          }`}
        >
          <Sparkles className="h-3.5 w-3.5" /> AI background
        </button>
      </div>

      {backdropMode === "image" && !batchMode && (
        <div className="space-y-2 rounded-xl border border-violet-200 bg-violet-50/70 p-3 dark:border-violet-900/60 dark:bg-violet-950/20">
          <label htmlFor="ai-background-prompt" className="block text-xs font-semibold text-zinc-700 dark:text-zinc-200">
            Describe your new background
          </label>
          <textarea
            id="ai-background-prompt"
            value={backgroundPrompt}
            onChange={(event) => setBackgroundPrompt(event.target.value)}
            maxLength={1000}
            rows={2}
            placeholder="Sunlit garden with soft flowers, shallow depth of field"
            className="w-full resize-y rounded-lg border border-zinc-200 bg-white px-3 py-2 text-sm outline-none focus:border-violet-400 focus:ring-2 focus:ring-violet-400/20 dark:border-zinc-700 dark:bg-zinc-900"
          />
          <button
            type="button"
            onClick={() => void generateBackground()}
            disabled={isGeneratingBackground || !resultUrl || (!isUnlimited && credits <= 0)}
            className="inline-flex min-h-10 items-center justify-center gap-2 rounded-lg bg-violet-600 px-3.5 py-2 text-xs font-semibold text-white transition-colors hover:bg-violet-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {isGeneratingBackground ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
            {isGeneratingBackground ? backgroundGenerationStage : generatedBackgroundUrl ? "Generate another" : "Generate AI background"}
          </button>
          {!resultUrl && <span className="ml-2 text-[11px] text-zinc-500">Remove the photo background first.</span>}
        </div>
      )}
    </div>
  );

  if (batchMode) {
    const queuedItems = batchItems.filter((item) => item.status === "queued");
    const completedItems = batchItems.filter((item) => item.status === "success");
    const failedItems = batchItems.filter((item) => item.status === "failed");
    const finishedCount = completedItems.length + failedItems.length;
    const progressPct = batchItems.length
      ? Math.round((finishedCount / batchItems.length) * 100)
      : 0;
    return (
      <div className="mx-auto max-w-5xl px-4 py-8 sm:px-6 lg:px-8">
        <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
          <div>
            <div className="mb-2 inline-flex items-center gap-1.5 rounded-full border border-violet-200 bg-violet-50 px-3 py-1 text-xs font-medium text-violet-700 dark:border-violet-900/60 dark:bg-violet-950/40 dark:text-violet-300">
              <Archive className="h-3.5 w-3.5" /> Batch Background Remover
            </div>
            <h1 className="text-2xl font-bold tracking-tight sm:text-3xl">Process a batch of images</h1>
            <p className="mt-1 text-sm text-zinc-600 dark:text-zinc-400">Choose up to 50 JPG, PNG, or WebP images. Uses your selected stage and edge refinement settings sequentially.</p>
          </div>
          <button type="button" onClick={() => setBatchMode(false)} className="rounded-xl border border-zinc-200 px-3.5 py-2 text-xs font-medium transition-colors hover:bg-zinc-100 dark:border-zinc-800 dark:hover:bg-zinc-900">Single image mode</button>
        </div>

        {errorMsg && <div role="alert" className="mb-5 rounded-xl border border-rose-300 bg-rose-50 p-3.5 text-sm text-rose-900 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-200">{errorMsg}<button type="button" onClick={() => setErrorMsg(null)} className="ml-2 underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2">Dismiss</button></div>}

        <div className="space-y-5 rounded-2xl border border-zinc-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-900 sm:p-6">
          <input ref={batchFileInputRef} type="file" multiple accept="image/jpeg,image/png,image/webp" className="hidden" aria-label="Choose images for batch background removal" onChange={(event) => { selectBatchFiles(event.target.files); event.target.value = ""; }} />
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="text-sm">
              <span className="font-semibold">
                Available credits: {isUnlimited ? "Unlimited (Dev)" : credits}
              </span>
              <span className="ml-2 text-zinc-500 dark:text-zinc-400">
                {batchItems.length}/{stageFeatures.batch_max} images selected
              </span>
            </div>
            <button type="button" disabled={isBatchProcessing} onClick={() => batchFileInputRef.current?.click()} className="inline-flex min-h-10 items-center gap-2 rounded-xl bg-violet-600 px-4 text-sm font-semibold text-white transition hover:bg-violet-500 disabled:opacity-50"><ImagePlus className="h-4 w-4" />{batchItems.length ? "Choose images" : `Choose up to ${stageFeatures.batch_max} images`}</button>
          </div>

          {/* Batch Stage Selector */}
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-zinc-200 bg-zinc-50/60 p-3 text-xs dark:border-zinc-800 dark:bg-zinc-950/40">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="font-semibold text-zinc-600 dark:text-zinc-300 mr-1">Stage:</span>
              {stages.map((s) => (
                <button
                  key={s.id}
                  type="button"
                  disabled={isBatchProcessing}
                  onClick={() => setTier(s.id)}
                  className={`rounded-lg border px-2.5 py-1 font-medium transition-colors disabled:opacity-50 ${
                    tier === s.id
                      ? "border-violet-500 bg-violet-600 text-white"
                      : "border-zinc-200 bg-white text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300"
                  }`}
                >
                  {s.name}
                </button>
              ))}
            </div>
            <span className="text-zinc-500 dark:text-zinc-400">
              Edges: Feather {feather}px · Smooth {smooth} · Shift {shiftEdge > 0 ? `+${shiftEdge}` : shiftEdge}px
            </span>
          </div>

          {/* Batch Background Selector */}
          <div className="rounded-xl border border-zinc-200 bg-zinc-50/60 p-3 dark:border-zinc-800 dark:bg-zinc-950/40">
            {renderBackgroundControl()}
          </div>

          {batchItems.length > 0 ? <>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-xs text-zinc-600 dark:text-zinc-400">
                <span>Queue progress: {finishedCount}/{batchItems.length} finished ({completedItems.length} done{failedItems.length ? `, ${failedItems.length} failed` : ""})</span>
                <span className="font-mono font-medium">{progressPct}%</span>
              </div>
              <div role="progressbar" aria-valuenow={progressPct} aria-valuemin={0} aria-valuemax={100} className="h-2 overflow-hidden rounded-full bg-zinc-200 dark:bg-zinc-800">
                <div className="h-full rounded-full bg-gradient-to-r from-violet-600 to-cyan-500 transition-all duration-300" style={{ width: `${progressPct}%` }} />
              </div>
            </div>

            <ul className="divide-y divide-zinc-200 rounded-xl border border-zinc-200 dark:divide-zinc-800 dark:border-zinc-800">
              {batchItems.map((item) => <li key={item.id} className="flex flex-wrap items-center gap-3 p-3 sm:p-4">
                {item.thumbUrl && (
                  <img
                    src={item.resultUrl || item.thumbUrl}
                    alt={item.file.name}
                    style={
                      item.resultUrl && backdropMode === "color"
                        ? { backgroundColor: bgColor }
                        : undefined
                    }
                    className={`h-11 w-11 shrink-0 rounded-lg border border-zinc-200 object-cover dark:border-zinc-700 ${
                      item.resultUrl && backdropMode === "color" ? "" : "bg-checkerboard"
                    }`}
                  />
                )}
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 text-sm font-medium">
                    <span className="truncate">{item.file.name}</span>
                    {item.status === "queued" && <span className="shrink-0 rounded-full bg-zinc-100 px-2 py-0.5 text-[11px] text-zinc-600 dark:bg-zinc-800 dark:text-zinc-300">Waiting</span>}
                    {item.status === "processing" && <span className="shrink-0 rounded-full bg-violet-100 px-2 py-0.5 text-[11px] text-violet-700 dark:bg-violet-950/60 dark:text-violet-300" role="status">Processing…</span>}
                    {item.status === "success" && <span className="shrink-0 rounded-full bg-emerald-100 px-2 py-0.5 text-[11px] text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">Done</span>}
                    {item.status === "failed" && <span className="shrink-0 rounded-full bg-rose-100 px-2 py-0.5 text-[11px] text-rose-700 dark:bg-rose-950/60 dark:text-rose-300">Failed</span>}
                  </div>
                  <div className="mt-1 text-xs text-zinc-500">{(item.file.size / (1024 * 1024)).toFixed(2)} MB</div>
                  {item.error && <p className="mt-1 text-xs text-rose-600 dark:text-rose-400">{item.error}</p>}
                </div>
                {item.status === "success" && <button type="button" onClick={() => downloadBatchItem(item)} className="rounded-lg border border-zinc-200 px-3 py-2 text-xs font-medium hover:bg-zinc-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet-500 dark:border-zinc-700 dark:hover:bg-zinc-800"><Download className="mr-1 inline h-3.5 w-3.5" />Download</button>}
                {item.status === "failed" && <button type="button" disabled={isBatchProcessing || credits < 1} onClick={() => retryBatchItem(item)} className="rounded-lg border border-zinc-200 px-3 py-2 text-xs font-medium hover:bg-zinc-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet-500 disabled:opacity-50 dark:border-zinc-700 dark:hover:bg-zinc-800"><RefreshCw className="mr-1 inline h-3.5 w-3.5" />Retry</button>}
                {!isBatchProcessing && item.status !== "processing" && <button type="button" onClick={() => {
                  if (item.resultUrl) URL.revokeObjectURL(item.resultUrl);
                  if (item.thumbUrl) URL.revokeObjectURL(item.thumbUrl);
                  const remaining = batchItemsRef.current.filter((entry) => entry.id !== item.id);
                  batchItemsRef.current = remaining;
                  setBatchItems(remaining);
                }} aria-label={`Remove ${item.file.name} from batch`} className="rounded-lg px-2 py-2 text-xs text-zinc-500 hover:bg-zinc-100 hover:text-zinc-900 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet-500 dark:hover:bg-zinc-800 dark:hover:text-white">Remove</button>}
              </li>)}
            </ul>
            <div className="flex flex-wrap items-center gap-3">
              <button type="button" disabled={isBatchProcessing || !queuedItems.length} onClick={() => void runBatch(queuedItems)} className="min-h-11 rounded-xl bg-gradient-to-r from-violet-600 via-fuchsia-600 to-cyan-600 px-5 text-sm font-semibold text-white shadow-sm transition-opacity hover:opacity-95 disabled:cursor-not-allowed disabled:opacity-50">{isBatchProcessing ? "Processing batch…" : `Remove backgrounds (${queuedItems.length})`}</button>
              {completedItems.length > 0 && <button type="button" onClick={() => void downloadBatchZip()} className="inline-flex min-h-11 items-center gap-2 rounded-xl border border-zinc-200 px-4 text-sm font-semibold hover:bg-zinc-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet-500 dark:border-zinc-700 dark:hover:bg-zinc-800"><Archive className="h-4 w-4" />Download all (ZIP)</button>}
              {failedItems.length > 0 && <button type="button" disabled={isBatchProcessing || credits < failedItems.length} onClick={() => void runBatch(failedItems)} className="inline-flex min-h-11 items-center gap-2 rounded-xl border border-rose-300 bg-rose-50 px-4 text-sm font-semibold text-rose-700 hover:bg-rose-100 disabled:opacity-50 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-200"><RefreshCw className="h-4 w-4" />Retry failed ({failedItems.length})</button>}
            </div>
            <p className="text-xs text-zinc-500 dark:text-zinc-400">Processing is sequential (with up to 2 automatic retries on busy/timeout). Failed images do not use a credit.</p>
          </> : <div className="rounded-xl border border-dashed border-zinc-300 p-8 text-center text-sm text-zinc-500 dark:border-zinc-700">Select up to 50 images to start your batch. Your originals stay on this device.</div>}
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-7xl px-4 py-8 sm:px-6 lg:px-8">
      {/* Header */}
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="inline-flex items-center gap-1.5 rounded-full border border-violet-200 dark:border-violet-900/60 bg-violet-50 dark:bg-violet-950/40 px-3 py-1 text-xs font-medium text-violet-700 dark:text-violet-300 mb-2">
            <Sparkles className="h-3.5 w-3.5" />
            Tool 1 • Background Remover
          </div>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight">
            AI Background Remover
          </h1>
          <p className="text-sm text-zinc-600 dark:text-zinc-400 mt-1">
            Instant full-resolution cutouts, custom colors, gradients, AI backdrops, and touch-up brush.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <button type="button" onClick={() => { if (backdropMode === "image") setBackdropMode("transparent"); setBatchMode(true); setErrorMsg(null); }} disabled={isProcessing} className="inline-flex items-center gap-1.5 rounded-xl border border-violet-200 px-3.5 py-2 text-xs font-medium text-violet-700 transition-colors hover:bg-violet-50 disabled:opacity-50 dark:border-violet-900/60 dark:text-violet-300 dark:hover:bg-violet-950/40">
            <Archive className="h-3.5 w-3.5" /> Batch mode
          </button>
          {file && <button type="button" onClick={resetAll} className="inline-flex items-center gap-1.5 rounded-xl border border-zinc-200 px-3.5 py-2 text-xs font-medium transition-colors hover:bg-zinc-100 dark:border-zinc-800 dark:hover:bg-zinc-900"><Trash2 className="h-3.5 w-3.5" />New Image</button>}
        </div>
      </div>

      {/* Alerts */}
      {qualityWarning && (
        <div className="mb-5 flex items-start justify-between gap-3 rounded-xl border border-amber-300/80 dark:border-amber-800/80 bg-amber-50 dark:bg-amber-950/30 p-3.5 text-sm text-amber-900 dark:text-amber-200">
          <div className="flex items-start gap-3">
            <AlertTriangle className="h-5 w-5 shrink-0 text-amber-500 mt-0.5" />
            <div>
              <p className="font-semibold">
                {qualityWarning.toLowerCase().includes("ram") ||
                qualityWarning.toLowerCase().includes("mode") ||
                qualityWarning.toLowerCase().includes("unavailable") ||
                qualityWarning.toLowerCase().includes("used ")
                  ? "Processing Info"
                  : "Image Quality Tip"}
              </p>
              <p className="text-xs mt-0.5 opacity-90">{qualityWarning}</p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => setQualityWarning(null)}
            className="shrink-0 text-xs font-medium underline opacity-80 hover:opacity-100"
          >
            Dismiss
          </button>
        </div>
      )}

      {errorMsg && (
        <div role="alert" className="mb-5 flex items-start justify-between gap-3 rounded-xl border border-rose-300/80 dark:border-rose-800/80 bg-rose-50 dark:bg-rose-950/30 p-3.5 text-sm text-rose-900 dark:text-rose-200">
          <div className="flex items-start gap-3">
            <AlertTriangle className="h-5 w-5 shrink-0 text-rose-500 mt-0.5" />
            <div>
              <p className="font-semibold">Something went wrong</p>
              <p className="text-xs mt-0.5 opacity-90">{errorMsg}</p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => setErrorMsg(null)}
            className="shrink-0 text-xs font-medium underline opacity-80 hover:opacity-100"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* Upload Dropzone OR Studio Grid */}
      {!originalUrl ? (
        <div className="space-y-4">
          <div
            onDragOver={(e) => {
              e.preventDefault();
              setIsDragging(true);
            }}
            onDragLeave={() => setIsDragging(false)}
            onDrop={handleDrop}
            onClick={() => fileInputRef.current?.click()}
            className={`flex min-h-[260px] sm:min-h-[340px] cursor-pointer flex-col items-center justify-center rounded-3xl border-2 border-dashed p-5 sm:p-8 text-center transition-all ${
              isDragging
                ? "border-violet-500 bg-violet-50/50 dark:bg-violet-950/20"
                : "border-zinc-300 dark:border-zinc-800 bg-white dark:bg-zinc-900/50 hover:border-violet-400 dark:hover:border-violet-700"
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
            <div className="mb-4 flex h-16 w-16 items-center justify-center rounded-2xl bg-gradient-to-br from-violet-600/15 to-cyan-500/15 text-violet-600 dark:text-violet-400">
              <ImagePlus className="h-8 w-8" />
            </div>
            <h2 className="text-lg font-semibold">
              Drag &amp; drop your photo for instant cutout
            </h2>
            <p className="mt-1.5 text-sm text-zinc-500 dark:text-zinc-400">
              Auto-removes background immediately • JPG, PNG, WebP up to 20 MB
            </p>
            <button
              type="button"
              className="mt-6 rounded-xl bg-zinc-900 dark:bg-white px-5 py-2.5 text-sm font-semibold text-white dark:text-zinc-900 hover:opacity-90 transition-opacity"
            >
              Upload Image
            </button>
          </div>

          {/* One-Click Sample Photos */}
          <div className="flex flex-wrap items-center justify-center gap-2.5 text-xs">
            <span className="text-zinc-500 dark:text-zinc-400 font-medium">
              No image? Try a sample:
            </span>
            {SAMPLES.map((sample) => (
              <button
                key={sample.id}
                type="button"
                onClick={() => handleSampleClick(sample)}
                className="inline-flex items-center gap-1.5 rounded-full border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 px-3 py-1.5 font-medium text-zinc-700 dark:text-zinc-200 hover:border-violet-400 hover:text-violet-600 dark:hover:text-violet-400 transition-colors"
              >
                <Sparkles className="h-3 w-3 text-violet-500" />
                {sample.label}
              </button>
            ))}
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
          {/* Left: Canvas / Slider Area */}
          <div className="lg:col-span-8 space-y-4">
            {jobProgress && (
              <div className="rounded-xl border border-violet-200 dark:border-violet-900/60 bg-white dark:bg-zinc-900 p-3.5">
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="font-semibold text-zinc-800 dark:text-zinc-100">{jobProgress.stage}</span>
                  <span className="text-zinc-500 dark:text-zinc-400">
                    {jobProgress.queuePosition > 0
                      ? `Queue position ${jobProgress.queuePosition}`
                      : `${jobProgress.elapsed}s elapsed · about ${jobProgress.eta}s left`}
                  </span>
                </div>
                <div className="h-2 overflow-hidden rounded-full bg-zinc-100 dark:bg-zinc-800">
                  <div className="h-full rounded-full bg-gradient-to-r from-violet-600 to-cyan-500 transition-[width] duration-500" style={{ width: `${Math.max(3, jobProgress.progress)}%` }} />
                </div>
                <div className="mt-2 flex items-center justify-between text-[11px] text-zinc-500 dark:text-zinc-400">
                  <span>{jobProgress.progress}%</span>
                  <button type="button" disabled={!activeJobId} onClick={() => void cancelRemoval()} className="font-semibold text-rose-600 hover:text-rose-500 disabled:opacity-40">Cancel</button>
                </div>
              </div>
            )}
            {resultUrl ? (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2 sm:gap-3">
                  <div className="inline-flex rounded-xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-1 text-xs font-medium">
                    <button
                      type="button"
                      onClick={() => setStudioView("compare")}
                      className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 transition-colors ${
                        studioView === "compare"
                          ? "bg-violet-600 text-white"
                          : "text-zinc-600 dark:text-zinc-400 hover:text-zinc-900 dark:hover:text-zinc-100"
                      }`}
                    >
                      <SplitSquareHorizontal className="h-3.5 w-3.5" />
                      Before / After
                    </button>
                    <button
                      type="button"
                      disabled={!stageFeatures.erase_restore}
                      onClick={() => setStudioView("brush")}
                      className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 transition-colors disabled:cursor-not-allowed disabled:opacity-45 ${
                        studioView === "brush"
                          ? "bg-violet-600 text-white"
                          : "text-zinc-600 dark:text-zinc-400 hover:text-zinc-900 dark:hover:text-zinc-100"
                      }`}
                    >
                      {stageFeatures.erase_restore ? (
                        <Brush className="h-3.5 w-3.5" />
                      ) : (
                        <Lock className="h-3.5 w-3.5" />
                      )}
                      Touch-Up Brush
                    </button>
                    {stageFeatures.erase_restore && !stageFeatures.click_to_edit && (
                      <button
                        type="button"
                        disabled
                        aria-disabled="true"
                        title="Click to keep / remove — Coming soon"
                        className="flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-zinc-500 dark:text-zinc-400 opacity-60 cursor-not-allowed"
                      >
                        <span>Click to keep / remove</span>
                        <span className="rounded bg-zinc-200/80 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-zinc-600 dark:bg-zinc-800 dark:text-zinc-300">
                          Coming soon
                        </span>
                      </button>
                    )}
                    {!stageFeatures.erase_restore && (() => {
                      const req = findUpgradeStageForFeature("erase_restore");
                      return (
                        <button
                          type="button"
                          onClick={() => setTier(req.id)}
                          className="ml-1 inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-amber-700 hover:bg-amber-50 dark:text-amber-300 dark:hover:bg-amber-950/40"
                        >
                          <Lock className="h-3 w-3" />
                          Available in {req.name}
                        </button>
                      );
                    })()}
                  </div>

                  {processingMs !== null && (
                    <span className="inline-flex items-center gap-1.5 text-xs text-emerald-600 dark:text-emerald-400 font-medium">
                      <CheckCircle2 className="h-4 w-4" />
                      Done in {(processingMs / 1000).toFixed(2)}s
                      {tierUsed ? ` • ${tierUsed}` : ""}
                      {dimensions ? ` • ${dimensions.w}×${dimensions.h}px` : ""}
                    </span>
                  )}
                </div>

                {studioView === "compare" ? (
                  <BeforeAfterSlider
                    beforeSrc={originalUrl}
                    afterSrc={resultUrl}
                    previewBgColor={backdropMode === "color" ? bgColor : null}
                    previewBgImage={backdropMode === "image" ? generatedBackgroundUrl : null}
                    afterFilter={activeAfterFilter}
                  />
                ) : (
                  <BrushTouchupCanvas
                    originalSrc={originalUrl}
                    originalFile={file}
                    resultSrc={resultUrl}
                    onUpdatedResult={(newUrl) => {
                      setResultUrl(newUrl);
                      setHasEditedAlpha(true);
                    }}
                  />
                )}
              </>
            ) : (
              <div className="relative aspect-[4/3] w-full overflow-hidden rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-zinc-100 dark:bg-zinc-900 flex items-center justify-center">
                <img
                  src={originalUrl}
                  alt="Uploaded preview"
                  className="max-h-full max-w-full object-contain"
                />
                {isProcessing && (
                  <div className="absolute inset-0 flex flex-col items-center justify-center bg-black/60 backdrop-blur-sm text-white p-6 text-center">
                    <Loader2 className="h-10 w-10 animate-spin text-violet-400 mb-3" />
                    <p className="text-sm font-semibold">{jobProgress?.stage ?? "Starting background removal"}</p>
                    <p className="text-xs text-zinc-300 mt-1">
                      {jobProgress ? `${jobProgress.elapsed}s elapsed · about ${jobProgress.eta}s left` : `Stage: ${stages.find((s) => s.id === tier)?.name ?? tier}`}
                    </p>
                  </div>
                )}
              </div>
            )}
          </div>

          {/* Right: Controls Sidebar */}
          <div className="lg:col-span-4 space-y-5">
            <div className="rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-5 space-y-5">
              {/* Photo Type Presets */}
              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400 mb-2">
                  Photo type
                </label>
                <div className="grid grid-cols-2 gap-1.5 text-xs">
                  {PHOTO_TYPE_PRESETS.map((preset) => (
                    <button
                      key={preset.id}
                      type="button"
                      onClick={() => applyPhotoTypePreset(preset.id)}
                      className={`rounded-lg border px-2.5 py-2 text-left font-medium transition-colors ${
                        photoType === preset.id
                          ? "border-violet-500 bg-violet-50/70 text-violet-700 dark:bg-violet-950/30 dark:text-violet-300"
                          : "border-zinc-200 dark:border-zinc-800 hover:border-zinc-300 dark:hover:border-zinc-700"
                      }`}
                    >
                      {preset.label}
                    </button>
                  ))}
                </div>
              </div>

              {/* Stage Selection */}
              <div className="border-t border-zinc-200 dark:border-zinc-800 pt-4">
                <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
                  <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
                    Cutout Stage
                  </label>
                  {suggestedNote && (
                    <span className="text-[11px] font-medium text-violet-600 dark:text-violet-300">
                      {suggestedNote}
                    </span>
                  )}
                </div>
                <div className="grid grid-cols-1 gap-2">
                  {stages.map((s) => (
                    <button
                      key={s.id}
                      type="button"
                      onClick={() => setTier(s.id)}
                      className={`text-left rounded-xl border p-3 transition-all ${
                        tier === s.id
                          ? "border-violet-500 bg-violet-50/70 dark:bg-violet-950/30"
                          : "border-zinc-200 dark:border-zinc-800 hover:border-zinc-300 dark:hover:border-zinc-700"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="text-sm font-semibold">{s.name}</span>
                          {s.recommended && (
                            <span className="rounded-full bg-violet-600/15 px-2 py-0.5 text-[10px] font-semibold text-violet-700 dark:bg-violet-500/20 dark:text-violet-300">
                              Recommended
                            </span>
                          )}
                        </div>
                        <span className="text-[11px] font-medium capitalize text-zinc-500 dark:text-zinc-400">
                          {s.speed}
                        </span>
                      </div>
                      <div className="mt-0.5 truncate text-xs text-zinc-500 dark:text-zinc-400">
                        {s.use_for}
                      </div>
                    </button>
                  ))}
                </div>
              </div>

              {/* Edge Refinement Sliders */}
              <div className="border-t border-zinc-200 dark:border-zinc-800 pt-4 space-y-3.5">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
                    <SlidersHorizontal className="h-3.5 w-3.5" />
                    Edge Refinement
                  </div>
                  {!stageFeatures.edge_sliders && (() => {
                    const req = findUpgradeStageForFeature("edge_sliders");
                    return (
                      <button
                        type="button"
                        onClick={() => setTier(req.id)}
                        className="inline-flex items-center gap-1 rounded-md border border-amber-300/70 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300"
                      >
                        <Lock className="h-3 w-3" />
                        Available in {req.name}
                      </button>
                    );
                  })()}
                </div>

                <div className={!stageFeatures.edge_sliders ? "opacity-50 pointer-events-none select-none space-y-3.5" : "space-y-3.5"}>
                  <div>
                    <div className="flex justify-between text-xs mb-1">
                      <span>Feather</span>
                      <span className="font-mono text-zinc-500">{feather}px</span>
                    </div>
                    <input
                      type="range"
                      min={0}
                      max={20}
                      step={1}
                      disabled={!stageFeatures.edge_sliders}
                      value={feather}
                      onChange={(e) => setFeather(Number(e.target.value))}
                      className="w-full accent-violet-600"
                    />
                  </div>

                  <div>
                    <div className="flex justify-between text-xs mb-1">
                      <span>Smooth</span>
                      <span className="font-mono text-zinc-500">{smooth}</span>
                    </div>
                    <input
                      type="range"
                      min={0}
                      max={10}
                      step={1}
                      disabled={!stageFeatures.edge_sliders}
                      value={smooth}
                      onChange={(e) => setSmooth(Number(e.target.value))}
                      className="w-full accent-violet-600"
                    />
                  </div>

                  <div>
                    <div className="flex justify-between text-xs mb-1">
                      <span>Shift Edge</span>
                      <span className="font-mono text-zinc-500">
                        {shiftEdge > 0 ? `+${shiftEdge}` : shiftEdge}px
                      </span>
                    </div>
                    <input
                      type="range"
                      min={-10}
                      max={10}
                      step={1}
                      disabled={!stageFeatures.edge_sliders}
                      value={shiftEdge}
                      onChange={(e) => setShiftEdge(Number(e.target.value))}
                      className="w-full accent-violet-600"
                    />
                  </div>
                </div>

                {/* Hair Detail Control */}
                <div className="pt-2 border-t border-zinc-200/70 dark:border-zinc-800/70">
                  <div className="flex items-center justify-between gap-2 text-xs mb-1">
                    <span>Hair Detail</span>
                    {!stageFeatures.hair_detail ? (() => {
                      const req = findUpgradeStageForFeature("hair_detail");
                      return (
                        <button
                          type="button"
                          onClick={() => setTier(req.id)}
                          className="inline-flex items-center gap-1 rounded-md border border-amber-300/70 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300"
                        >
                          <Lock className="h-3 w-3" />
                          Available in {req.name}
                        </button>
                      );
                    })() : (
                      <span className="font-mono text-zinc-500">{hairDetail}%</span>
                    )}
                  </div>
                  <input
                    type="range"
                    min={0}
                    max={100}
                    step={5}
                    disabled={!stageFeatures.hair_detail}
                    value={hairDetail}
                    onChange={(e) => setHairDetail(Number(e.target.value))}
                    className="w-full accent-violet-600 disabled:opacity-45"
                  />
                </div>
              </div>

              {/* Re-process Action */}
              {estimatedSec !== null && (
                <p className={`text-xs ${estimatedSec > 60 ? "text-amber-700 dark:text-amber-300" : "text-zinc-500 dark:text-zinc-400"}`}>
                  Estimated processing time: about {estimatedSec}s.{estimatedSec > 60 ? " Standard or a smaller image should finish sooner; you can still continue with this stage." : ""}
                </p>
              )}
              <button
                type="button"
                onClick={runRemoval}
                disabled={isProcessing}
                className="w-full flex items-center justify-center gap-2 rounded-xl bg-gradient-to-r from-violet-600 via-fuchsia-600 to-cyan-600 px-4 py-3 text-sm font-semibold text-white shadow-md hover:opacity-95 disabled:opacity-50 transition-opacity"
              >
                {isProcessing ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" />
                    Processing...
                  </>
                ) : resultUrl ? (
                  <>
                    <RefreshCw className="h-4 w-4" />
                    Re-process with Settings
                  </>
                ) : (
                  <>
                    <Sparkles className="h-4 w-4" />
                    Remove Background
                  </>
                )}
              </button>

              {/* Pro Subject Polish (Shadow, E-commerce, Sticker Outline & Presets) */}
              {resultUrl && (
                <div className="border-t border-zinc-200 dark:border-zinc-800 pt-4 space-y-3.5">
                  <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
                    <Sparkles className="h-3.5 w-3.5" />
                    Subject Polish
                  </div>

                  {/* Soft Drop Shadow */}
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2 text-xs">
                      <label className="flex items-center gap-2 font-medium cursor-pointer select-none">
                        <input
                          type="checkbox"
                          disabled={!stageFeatures.drop_shadow}
                          checked={stageFeatures.drop_shadow && dropShadowEnabled}
                          onChange={(e) => setDropShadowEnabled(e.target.checked)}
                          className="rounded accent-violet-600 disabled:opacity-45"
                        />
                        Soft Drop Shadow
                      </label>
                      {!stageFeatures.drop_shadow && (() => {
                        const req = findUpgradeStageForFeature("drop_shadow");
                        return (
                          <button
                            type="button"
                            onClick={() => setTier(req.id)}
                            className="inline-flex items-center gap-1 rounded-md border border-amber-300/70 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300"
                          >
                            <Lock className="h-3 w-3" />
                            Available in {req.name}
                          </button>
                        );
                      })()}
                    </div>
                    {stageFeatures.drop_shadow && dropShadowEnabled && (
                      <div className="space-y-2 rounded-xl border border-zinc-200 dark:border-zinc-800 p-2.5 text-xs">
                        <div>
                          <div className="flex justify-between mb-0.5">
                            <span>Opacity</span>
                            <span className="font-mono text-zinc-500">{shadowOpacity}%</span>
                          </div>
                          <input
                            type="range"
                            min={0}
                            max={60}
                            step={5}
                            value={shadowOpacity}
                            onChange={(e) => setShadowOpacity(Number(e.target.value))}
                            className="w-full accent-violet-600"
                          />
                        </div>
                        <div>
                          <div className="flex justify-between mb-0.5">
                            <span>Blur</span>
                            <span className="font-mono text-zinc-500">{shadowBlur}px</span>
                          </div>
                          <input
                            type="range"
                            min={10}
                            max={60}
                            step={2}
                            value={shadowBlur}
                            onChange={(e) => setShadowBlur(Number(e.target.value))}
                            className="w-full accent-violet-600"
                          />
                        </div>
                        <div>
                          <div className="flex justify-between mb-0.5">
                            <span>Offset Y</span>
                            <span className="font-mono text-zinc-500">{shadowOffsetY}px</span>
                          </div>
                          <input
                            type="range"
                            min={0}
                            max={40}
                            step={2}
                            value={shadowOffsetY}
                            onChange={(e) => setShadowOffsetY(Number(e.target.value))}
                            className="w-full accent-violet-600"
                          />
                        </div>
                      </div>
                    )}
                  </div>

                  {/* E-commerce Square Preset */}
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2 text-xs">
                      <label className="flex items-center gap-2 font-medium cursor-pointer select-none">
                        <input
                          type="checkbox"
                          disabled={!stageFeatures.ecommerce_preset}
                          checked={stageFeatures.ecommerce_preset && ecommerceEnabled}
                          onChange={(e) => setEcommerceEnabled(e.target.checked)}
                          className="rounded accent-violet-600 disabled:opacity-45"
                        />
                        E-commerce Square
                      </label>
                      {!stageFeatures.ecommerce_preset && (() => {
                        const req = findUpgradeStageForFeature("ecommerce_preset");
                        return (
                          <button
                            type="button"
                            onClick={() => setTier(req.id)}
                            className="inline-flex items-center gap-1 rounded-md border border-amber-300/70 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300"
                          >
                            <Lock className="h-3 w-3" />
                            Available in {req.name}
                          </button>
                        );
                      })()}
                    </div>
                    {stageFeatures.ecommerce_preset && ecommerceEnabled && (
                      <div className="space-y-2 rounded-xl border border-zinc-200 dark:border-zinc-800 p-2.5 text-xs">
                        <div>
                          <div className="flex justify-between mb-0.5">
                            <span>Canvas Size</span>
                            <span className="font-mono text-zinc-500">{ecommerceSize}×{ecommerceSize}px</span>
                          </div>
                          <input
                            type="range"
                            min={1000}
                            max={4000}
                            step={200}
                            value={ecommerceSize}
                            onChange={(e) => setEcommerceSize(Number(e.target.value))}
                            className="w-full accent-violet-600"
                          />
                        </div>
                        <div>
                          <div className="flex justify-between mb-0.5">
                            <span>Padding</span>
                            <span className="font-mono text-zinc-500">{ecommercePadding}%</span>
                          </div>
                          <input
                            type="range"
                            min={0}
                            max={20}
                            step={1}
                            value={ecommercePadding}
                            onChange={(e) => setEcommercePadding(Number(e.target.value))}
                            className="w-full accent-violet-600"
                          />
                        </div>
                        <div className="flex items-center justify-between gap-2">
                          <span>Canvas BG</span>
                          <div className="flex items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() => setEcommerceBg("#ffffff")}
                              className={`rounded border px-2 py-0.5 ${ecommerceBg === "#ffffff" ? "border-violet-500 bg-violet-50 dark:bg-violet-950/30" : "border-zinc-200 dark:border-zinc-700"}`}
                            >
                              White
                            </button>
                            <input
                              type="color"
                              value={ecommerceBg === "transparent" ? "#ffffff" : ecommerceBg}
                              onChange={(e) => setEcommerceBg(e.target.value)}
                              className="h-6 w-7 cursor-pointer rounded border border-zinc-300 dark:border-zinc-700 bg-transparent"
                            />
                          </div>
                        </div>
                      </div>
                    )}
                  </div>

                  <div>
                    <div className="flex items-center justify-between text-xs mb-1">
                      <span>Sticker Outline</span>
                      <div className="flex items-center gap-1.5">
                        <input
                          type="color"
                          value={outlineColor}
                          onChange={(e) => setOutlineColor(e.target.value)}
                          title="Outline color"
                          className="h-5 w-6 cursor-pointer rounded border border-zinc-300 dark:border-zinc-700 bg-transparent"
                        />
                        <span className="font-mono text-zinc-500">{outlinePx}px</span>
                      </div>
                    </div>
                    <input
                      type="range"
                      min={0}
                      max={12}
                      step={1}
                      value={outlinePx}
                      onChange={(e) => setOutlinePx(Number(e.target.value))}
                      className="w-full accent-violet-600"
                    />
                  </div>
                </div>
              )}

              {/* Saved Presets (Browser localStorage) */}
              {stageFeatures.presets && (
                <div className="border-t border-zinc-200 dark:border-zinc-800 pt-4 space-y-2.5">
                  <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
                    Saved Presets
                  </label>
                  <div className="flex gap-1.5">
                    <input
                      type="text"
                      value={presetNameInput}
                      onChange={(e) => setPresetNameInput(e.target.value)}
                      placeholder="Preset name..."
                      className="min-w-0 flex-1 rounded-lg border border-zinc-200 dark:border-zinc-700 bg-transparent px-2.5 py-1.5 text-xs outline-none focus:border-violet-500"
                    />
                    <button
                      type="button"
                      onClick={handleSavePreset}
                      className="shrink-0 rounded-lg bg-violet-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-violet-500"
                    >
                      Save preset
                    </button>
                  </div>
                  {savedPresets.length > 0 && (
                    <select
                      value={selectedPresetName}
                      onChange={(e) => handleLoadPreset(e.target.value)}
                      className="w-full rounded-lg border border-zinc-200 dark:border-zinc-700 bg-white dark:bg-zinc-900 px-2.5 py-1.5 text-xs outline-none focus:border-violet-500"
                    >
                      <option value="">Load saved preset...</option>
                      {savedPresets.map((p) => (
                        <option key={p.name} value={p.name}>
                          {p.name} ({p.tier})
                        </option>
                      ))}
                    </select>
                  )}
                </div>
              )}

              {/* Background Section (near download buttons) */}
              {resultUrl && (
                <div className="border-t border-zinc-200 dark:border-zinc-800 pt-4">
                  {renderBackgroundControl()}
                </div>
              )}

              {/* Export Section */}
              {resultUrl && (
                <div className="border-t border-zinc-200 dark:border-zinc-800 pt-4 space-y-3">
                  <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
                    Export Full Resolution
                  </label>

                  <div className="flex items-center justify-between gap-2 text-xs">
                    <label className="flex items-center gap-2 text-zinc-600 dark:text-zinc-300 cursor-pointer select-none">
                      <input
                        type="checkbox"
                        disabled={!stageFeatures.keep_icc}
                        checked={stageFeatures.keep_icc && keepIcc}
                        onChange={(e) => setKeepIcc(e.target.checked)}
                        className="rounded accent-violet-600 disabled:opacity-45"
                      />
                      Keep colour profile (ICC)
                    </label>
                    {!stageFeatures.keep_icc && (() => {
                      const req = findUpgradeStageForFeature("keep_icc");
                      return (
                        <button
                          type="button"
                          onClick={() => setTier(req.id)}
                          className="inline-flex items-center gap-1 rounded-md border border-amber-300/70 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300"
                        >
                          <Lock className="h-3 w-3" />
                          Available in {req.name}
                        </button>
                      );
                    })()}
                  </div>

                  {exportFormat === "png" && backdropMode === "transparent" && (
                    <label className="flex items-center gap-2 text-xs text-zinc-600 dark:text-zinc-300 cursor-pointer select-none">
                      <input
                        type="checkbox"
                        checked={trimTransparent}
                        onChange={(e) => setTrimTransparent(e.target.checked)}
                        className="rounded accent-violet-600"
                      />
                      Trim empty transparent margins
                    </label>
                  )}

                  <div className="grid grid-cols-4 gap-1.5 text-xs">
                    {(["png", "jpg", "webp", "tiff"] as const).map((fmt) => {
                      const allowed = stageFeatures.formats.includes(fmt);
                      const upgrade = allowed ? null : findUpgradeStageForFormat(fmt);
                      return (
                        <button
                          key={fmt}
                          type="button"
                          onClick={() => {
                            if (allowed) {
                              setExportFormat(fmt);
                            } else if (upgrade) {
                              setTier(upgrade.id);
                            }
                          }}
                          title={
                            allowed
                              ? `Export ${fmt.toUpperCase()}`
                              : `Available in ${upgrade?.name}`
                          }
                          className={`flex flex-col items-center justify-center rounded-lg border py-2 font-medium transition-colors ${
                            !allowed
                              ? "border-zinc-200/70 bg-zinc-50 text-zinc-400 dark:border-zinc-800 dark:bg-zinc-900/60"
                              : exportFormat === fmt
                              ? "border-violet-500 bg-violet-50 dark:bg-violet-950/30 text-violet-700 dark:text-violet-300"
                              : "border-zinc-200 dark:border-zinc-800"
                          }`}
                        >
                          <span className="inline-flex items-center gap-1 uppercase">
                            {!allowed && <Lock className="h-3 w-3" />}
                            {fmt}
                          </span>
                          {!allowed && upgrade && (
                            <span className="text-[9px] font-normal text-amber-600 dark:text-amber-400 leading-tight mt-0.5">
                              {upgrade.name}
                            </span>
                          )}
                        </button>
                      );
                    })}
                  </div>

                  {exportFormat === "jpg" && backdropMode === "transparent" && (
                    <p className="text-[11px] text-amber-600 dark:text-amber-400">
                      JPG does not support transparency and will fill the background with{" "}
                      <span className="font-mono">{bgColor}</span>. Use PNG for a transparent cutout.
                    </p>
                  )}

                  <div className="flex flex-col gap-2">
                    {backdropMode === "transparent" ? (
                      <button
                        type="button"
                        onClick={() => void handleDownload(exportFormat)}
                        disabled={isDownloadingBg}
                        className="w-full flex items-center justify-center gap-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition-colors disabled:opacity-50"
                      >
                        {isDownloadingBg ? (
                          <>
                            <Loader2 className="h-4 w-4 animate-spin" />
                            Compositing on server...
                          </>
                        ) : (
                          <>
                            <Download className="h-4 w-4" />
                            {exportFormat === "png"
                              ? "Download Transparent PNG"
                              : `Download ${exportFormat.toUpperCase()}`}
                          </>
                        )}
                      </button>
                    ) : (
                      <>
                        <button
                          type="button"
                          onClick={() => void handleDownload("png_flat")}
                          disabled={isDownloadingBg}
                          className="w-full flex items-center justify-center gap-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition-colors disabled:opacity-50"
                        >
                          {isDownloadingBg ? (
                            <>
                              <Loader2 className="h-4 w-4 animate-spin" />
                              Compositing on server...
                            </>
                          ) : (
                            <>
                              <Download className="h-4 w-4" />
                            {backdropMode === "image" ? "Download PNG with AI background" : "Download PNG (flat)"}
                            </>
                          )}
                        </button>

                        {stageFeatures.formats.includes("jpg") ? (
                          <button
                            type="button"
                            onClick={() => void handleDownload("jpg")}
                            disabled={isDownloadingBg}
                            className="w-full flex items-center justify-center gap-2 rounded-xl border border-emerald-500/40 bg-emerald-50 hover:bg-emerald-100 dark:bg-emerald-950/30 dark:hover:bg-emerald-950/50 px-4 py-2 text-xs font-semibold text-emerald-700 dark:text-emerald-300 transition-colors disabled:opacity-50"
                          >
                            <Download className="h-3.5 w-3.5" />
                            Download JPEG
                          </button>
                        ) : (() => {
                          const req = findUpgradeStageForFormat("jpg");
                          return (
                            <button
                              type="button"
                              onClick={() => setTier(req.id)}
                              className="w-full flex items-center justify-center gap-1.5 rounded-xl border border-amber-300/70 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300"
                            >
                              <Lock className="h-3.5 w-3.5" />
                              Download JPEG — Available in {req.name}
                            </button>
                          );
                        })()}

                        {(exportFormat === "webp" || (exportFormat === "tiff" && backdropMode !== "image")) && (
                          <button
                            type="button"
                            onClick={() => void handleDownload(exportFormat)}
                            disabled={isDownloadingBg}
                            className="w-full flex items-center justify-center gap-2 rounded-xl border border-zinc-200 dark:border-zinc-700 px-4 py-2 text-xs font-semibold hover:bg-zinc-100 dark:hover:bg-zinc-800 transition-colors disabled:opacity-50"
                          >
                            <Download className="h-3.5 w-3.5" />
                            Download {exportFormat.toUpperCase()}
                          </button>
                        )}
                      </>
                    )}

                    <button
                      type="button"
                      onClick={() => void handleSaveToLibrary()}
                      disabled={isSavingAsset || assetSaved}
                      className="w-full flex items-center justify-center gap-2 rounded-xl border border-violet-300 bg-violet-50 px-4 py-2.5 text-sm font-semibold text-violet-700 transition-colors hover:bg-violet-100 disabled:cursor-default disabled:opacity-70 dark:border-violet-800 dark:bg-violet-950/30 dark:text-violet-300 dark:hover:bg-violet-950/50"
                    >
                      {isSavingAsset ? <Loader2 className="h-4 w-4 animate-spin" /> : assetSaved ? <BookmarkCheck className="h-4 w-4" /> : <BookmarkPlus className="h-4 w-4" />}
                      {isSavingAsset ? "Saving to library…" : assetSaved ? "Saved to library" : "Save to library"}
                    </button>

                    <div className="space-y-1">
                      <button
                        type="button"
                        onClick={handleDownloadMask}
                        disabled={isDownloadingMask || !stageFeatures.mask_export}
                        className="w-full flex items-center justify-center gap-2 rounded-xl border border-zinc-200 dark:border-zinc-700 bg-zinc-50 dark:bg-zinc-800/60 hover:bg-zinc-100 dark:hover:bg-zinc-800 px-4 py-2 text-xs font-semibold text-zinc-700 dark:text-zinc-200 transition-colors disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        {!stageFeatures.mask_export ? (
                          <>
                            <Lock className="h-3.5 w-3.5" />
                            Download mask (PNG)
                          </>
                        ) : isDownloadingMask ? (
                          <>
                            <Loader2 className="h-3.5 w-3.5 animate-spin" />
                            Exporting mask...
                          </>
                        ) : (
                          <>
                            <Download className="h-3.5 w-3.5" />
                            Download mask (PNG)
                          </>
                        )}
                      </button>
                      {!stageFeatures.mask_export && (() => {
                        const req = findUpgradeStageForFeature("mask_export");
                        return (
                          <button
                            type="button"
                            onClick={() => setTier(req.id)}
                            className="w-full flex items-center justify-center gap-1 text-[11px] font-medium text-amber-700 hover:underline dark:text-amber-300"
                          >
                            <Lock className="h-3 w-3" />
                            Available in {req.name}
                          </button>
                        );
                      })()}
                    </div>
                  </div>

                  <SendToToolBar
                    imageUrl={resultUrl}
                    filename={file?.name || "zenvyra-cutout.png"}
                    currentTool="background-remover"
                  />
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
