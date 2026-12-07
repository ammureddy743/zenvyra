"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Brush, CloudDownload, CloudUpload, Download, ImagePlus, Layers3, Loader2, Trash2, X } from "lucide-react";
import { deleteAsset, deleteAssets, listAssets, type AssetRecord, type AssetType } from "@/lib/assetLibrary";
import { downloadAssetsFromCloud, syncAssetsToCloud } from "@/lib/assetSync";
import { useToolHandoff } from "./ToolHandoffContext";
import { useAuth } from "./AuthContext";

type Filter = "all" | AssetType;

function formatSize(bytes: number) {
  return bytes >= 1024 * 1024 ? `${(bytes / (1024 * 1024)).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function AssetLibrary() {
  const { sendAssetToEditor } = useToolHandoff();
  const { user, isSupabaseReady } = useAuth();
  const [assets, setAssets] = useState<AssetRecord[]>([]);
  const [thumbnailUrls, setThumbnailUrls] = useState<Record<string, string>>({});
  const [filter, setFilter] = useState<Filter>("all");
  const [selected, setSelected] = useState<AssetRecord | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [downloadingCloud, setDownloadingCloud] = useState(false);
  const [syncMessage, setSyncMessage] = useState<string | null>(null);
  const syncLockRef = useRef(false);

  useEffect(() => {
    let active = true;
    listAssets().then((items) => { if (active) setAssets(items); })
      .catch((reason: unknown) => { if (active) setError(reason instanceof Error ? reason.message : "Could not load saved assets."); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    const urls = Object.fromEntries(assets.map((asset) => [asset.id, URL.createObjectURL(asset.thumbnail)]));
    setThumbnailUrls(urls);
    return () => Object.values(urls).forEach((url) => URL.revokeObjectURL(url));
  }, [assets]);

  useEffect(() => {
    if (!selected) {
      setPreviewUrl(null);
      return;
    }
    const url = URL.createObjectURL(selected.image);
    setPreviewUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [selected]);

  const visibleAssets = useMemo(
    () => filter === "all" ? assets : assets.filter((asset) => asset.type === filter),
    [assets, filter]
  );

  const syncNow = useCallback(async () => {
    if (syncLockRef.current || !user || !isSupabaseReady) return;
    if (!assets.length) {
      setSyncMessage("There are no local assets to sync.");
      return;
    }
    syncLockRef.current = true;
    setSyncing(true);
    setSyncMessage("Syncing local assets…");
    try {
      const result = await syncAssetsToCloud(assets);
      setSyncMessage(result.uploaded
        ? `Synced ${result.uploaded} ${result.uploaded === 1 ? "asset" : "assets"} to your account.`
        : `All ${result.alreadySynced} assets are already synced.`);
    } catch (reason) {
      setSyncMessage(reason instanceof Error ? reason.message : "Could not sync your assets.");
    } finally {
      syncLockRef.current = false;
      setSyncing(false);
    }
  }, [assets, isSupabaseReady, user]);

  const downloadCloudAssets = useCallback(async () => {
    if (downloadingCloud || !user || !isSupabaseReady) return;
    setDownloadingCloud(true);
    setSyncMessage("Checking your cloud library…");
    try {
      const count = await downloadAssetsFromCloud(assets);
      setAssets(await listAssets());
      setSyncMessage(count ? `Downloaded ${count} ${count === 1 ? "asset" : "assets"} to this browser.` : "This browser already has all your cloud assets.");
    } catch (reason) {
      setAssets(await listAssets().catch(() => assets));
      setSyncMessage(reason instanceof Error ? reason.message : "Could not download cloud assets.");
    } finally {
      setDownloadingCloud(false);
    }
  }, [assets, downloadingCloud, isSupabaseReady, user]);

  useEffect(() => {
    if (!loading && user && isSupabaseReady && navigator.onLine) void syncNow();
    const handleOnline = () => { if (user && isSupabaseReady) void syncNow(); };
    window.addEventListener("online", handleOnline);
    return () => window.removeEventListener("online", handleOnline);
  }, [isSupabaseReady, loading, syncNow, user]);

  const allVisibleSelected = visibleAssets.length > 0 && visibleAssets.every((asset) => selectedIds.has(asset.id));

  const toggleSelection = (id: string) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleVisibleSelection = () => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (allVisibleSelected) visibleAssets.forEach((asset) => next.delete(asset.id));
      else visibleAssets.forEach((asset) => next.add(asset.id));
      return next;
    });
  };

  const removeAsset = async (asset: AssetRecord) => {
    try {
      await deleteAsset(asset.id);
      setAssets((current) => current.filter((item) => item.id !== asset.id));
      setSelectedIds((current) => { const next = new Set(current); next.delete(asset.id); return next; });
      if (selected?.id === asset.id) setSelected(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not delete this asset.");
    }
  };

  const removeSelected = async () => {
    const ids = [...selectedIds];
    try {
      await deleteAssets(ids);
      setAssets((current) => current.filter((asset) => !selectedIds.has(asset.id)));
      setSelectedIds(new Set());
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not delete the selected assets.");
    }
  };

  return (
    <main className="mx-auto min-h-[70vh] max-w-7xl px-4 py-10 sm:px-6 lg:px-8">
      <div className="mb-8 flex flex-wrap items-end justify-between gap-4">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.18em] text-violet-600 dark:text-violet-400">Your workspace</p>
          <h1 className="mt-2 text-3xl font-bold tracking-tight sm:text-4xl">Asset library</h1>
          <p className="mt-2 max-w-2xl text-sm text-zinc-600 dark:text-zinc-400">Saved on this browser. Full-resolution files stay on your device and are available after reload.</p>
        </div>
        <div className="flex items-center gap-2 rounded-xl border border-zinc-200 bg-white/80 px-3 py-2 text-xs text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900/70">
          <Layers3 className="h-4 w-4 text-violet-500" /> {assets.length} {assets.length === 1 ? "asset" : "assets"}
        </div>
      </div>

      {user && isSupabaseReady && (
        <div className="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-violet-200 bg-violet-50/70 px-4 py-3 dark:border-violet-900/60 dark:bg-violet-950/20">
          <div className="min-w-0">
            <p className="text-sm font-semibold">Cloud library sync</p>
            <p className="mt-0.5 text-xs text-zinc-500 dark:text-zinc-400">Uploads this browser’s saved assets to your signed-in Supabase account.</p>
            {syncMessage && <p role="status" className="mt-1 text-xs text-violet-700 dark:text-violet-300">{syncMessage}</p>}
          </div>
          <div className="flex flex-wrap gap-2">
            <button type="button" onClick={() => void syncNow()} disabled={syncing || downloadingCloud || loading || assets.length === 0} className="inline-flex shrink-0 items-center gap-2 rounded-lg bg-violet-600 px-3.5 py-2.5 text-xs font-semibold text-white hover:bg-violet-700 disabled:cursor-not-allowed disabled:opacity-50">
              {syncing ? <Loader2 className="h-4 w-4 animate-spin" /> : <CloudUpload className="h-4 w-4" />}
              {syncing ? "Uploading…" : "Upload local assets"}
            </button>
            <button type="button" onClick={() => void downloadCloudAssets()} disabled={syncing || downloadingCloud || loading} className="inline-flex shrink-0 items-center gap-2 rounded-lg border border-violet-300 px-3.5 py-2.5 text-xs font-semibold text-violet-700 hover:bg-violet-100 disabled:cursor-not-allowed disabled:opacity-50 dark:border-violet-800 dark:text-violet-300 dark:hover:bg-violet-950/40">
              {downloadingCloud ? <Loader2 className="h-4 w-4 animate-spin" /> : <CloudDownload className="h-4 w-4" />}
              {downloadingCloud ? "Downloading…" : "Download cloud assets"}
            </button>
          </div>
        </div>
      )}

      <div className="mb-6 flex flex-wrap gap-2" role="group" aria-label="Filter assets">
        {(["all", "cutout", "composite"] as Filter[]).map((value) => (
          <button key={value} type="button" onClick={() => { setFilter(value); setSelectedIds(new Set()); }} aria-pressed={filter === value}
            className={`rounded-full border px-4 py-2 text-sm font-medium capitalize transition ${filter === value ? "border-violet-500 bg-violet-600 text-white" : "border-zinc-200 bg-white/80 text-zinc-600 hover:border-violet-300 dark:border-zinc-800 dark:bg-zinc-900/70 dark:text-zinc-300"}`}>
            {value === "all" ? "All assets" : value === "cutout" ? "Cutouts" : "Composites"}
          </button>
        ))}
      </div>

      {!loading && visibleAssets.length > 0 && (
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-zinc-200 bg-white/70 px-3 py-2 dark:border-zinc-800 dark:bg-zinc-900/50">
          <label className="flex cursor-pointer items-center gap-2 text-sm text-zinc-600 dark:text-zinc-300">
            <input type="checkbox" checked={allVisibleSelected} onChange={toggleVisibleSelection} className="h-4 w-4 accent-violet-600" />
            Select visible ({visibleAssets.length})
          </label>
          {selectedIds.size > 0 && <button type="button" onClick={() => void removeSelected()} className="inline-flex items-center gap-2 rounded-lg bg-rose-600 px-3 py-2 text-xs font-semibold text-white hover:bg-rose-700"><Trash2 className="h-3.5 w-3.5" /> Delete {selectedIds.size} selected</button>}
        </div>
      )}

      {error && <p role="alert" className="mb-5 rounded-xl border border-rose-300 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-900 dark:bg-rose-950/30 dark:text-rose-300">{error}</p>}

      {loading ? (
        <div className="flex min-h-56 items-center justify-center gap-2 text-sm text-zinc-500"><Loader2 className="h-4 w-4 animate-spin" /> Loading your assets…</div>
      ) : visibleAssets.length ? (
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5">
          {visibleAssets.map((asset) => {
            return (
              <article key={asset.id} className="group relative overflow-hidden rounded-2xl border border-zinc-200 bg-white/85 shadow-sm dark:border-zinc-800 dark:bg-zinc-900/75">
                <label className="absolute left-2 top-2 z-10 flex h-7 w-7 cursor-pointer items-center justify-center rounded-lg bg-white/90 shadow dark:bg-zinc-950/90" aria-label={`Select ${asset.name}`}>
                  <input type="checkbox" checked={selectedIds.has(asset.id)} onChange={() => toggleSelection(asset.id)} className="h-4 w-4 accent-violet-600" />
                </label>
                <button type="button" className="block w-full text-left" onClick={() => setSelected(asset)} aria-label={`Preview ${asset.name}`}>
                  <div className={`aspect-square bg-checkerboard ${asset.type === "composite" ? "bg-zinc-100 dark:bg-zinc-800" : ""}`}>
                    {/* Blob thumbnails are stored in IndexedDB and kept small for gallery rendering. */}
                    {thumbnailUrls[asset.id] && <img src={thumbnailUrls[asset.id]} alt="" loading="lazy" decoding="async" className="h-full w-full object-contain transition-transform duration-200 group-hover:scale-[1.03]" />}
                  </div>
                  <div className="p-3">
                    <p className="truncate text-sm font-semibold">{asset.name}</p>
                    <p className="mt-1 text-xs capitalize text-zinc-500">{asset.type} · {formatSize(asset.size)}</p>
                    <p className="mt-1 text-[11px] text-zinc-400">{new Date(asset.savedAt).toLocaleDateString()}</p>
                  </div>
                </button>
                <div className="flex justify-end border-t border-zinc-100 px-3 py-2 dark:border-zinc-800">
                  <button type="button" onClick={() => void removeAsset(asset)} aria-label={`Delete ${asset.name}`} className="rounded-lg p-2 text-zinc-500 hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/30"><Trash2 className="h-4 w-4" /></button>
                </div>
              </article>
            );
          })}
        </div>
      ) : (
        <div className="flex min-h-72 flex-col items-center justify-center rounded-3xl border border-dashed border-zinc-300 bg-white/50 px-6 text-center dark:border-zinc-700 dark:bg-zinc-900/30">
          <div className="flex h-14 w-14 items-center justify-center rounded-2xl bg-violet-500/10 text-violet-600"><ImagePlus className="h-6 w-6" /></div>
          <h2 className="mt-4 text-lg font-semibold">Your library is empty</h2>
          <p className="mt-1 max-w-md text-sm text-zinc-500">Save a background cutout or generated composite from the Background Remover and it will appear here.</p>
        </div>
      )}

      {selected && previewUrl && (
        <div className="fixed inset-0 z-[80] flex items-center justify-center bg-black/75 p-4" role="dialog" aria-modal="true" aria-label={`Preview ${selected.name}`} onMouseDown={(event) => { if (event.target === event.currentTarget) setSelected(null); }}>
          <div className="w-full max-w-5xl overflow-hidden rounded-2xl border border-white/10 bg-white shadow-2xl dark:bg-zinc-950">
            <div className="flex items-center justify-between gap-4 border-b border-zinc-200 px-4 py-3 dark:border-zinc-800">
              <div className="min-w-0"><h2 className="truncate text-sm font-semibold">{selected.name}</h2><p className="text-xs capitalize text-zinc-500">{selected.type} · {formatSize(selected.size)}</p></div>
              <div className="flex shrink-0 items-center gap-2">
                <button type="button" onClick={async () => { try { await sendAssetToEditor(previewUrl, selected.name); setSelected(null); } catch (reason) { setError(reason instanceof Error ? reason.message : "Could not open this saved image."); } }} className="inline-flex items-center gap-2 rounded-lg border border-zinc-200 px-3 py-2 text-xs font-semibold text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-900"><Brush className="h-4 w-4" /> Open in brush editor</button>
                <a href={previewUrl} download={selected.name} className="inline-flex items-center gap-2 rounded-lg bg-violet-600 px-3 py-2 text-xs font-semibold text-white hover:bg-violet-700"><Download className="h-4 w-4" /> Download</a>
                <button type="button" onClick={() => setSelected(null)} aria-label="Close preview" className="rounded-lg p-2 text-zinc-500 hover:bg-zinc-100 dark:hover:bg-zinc-900"><X className="h-4 w-4" /></button>
              </div>
            </div>
            <div className={`flex max-h-[75vh] min-h-64 items-center justify-center overflow-auto bg-checkerboard p-4 ${selected.type === "composite" ? "bg-zinc-100 dark:bg-zinc-900" : ""}`}>
              <img src={previewUrl} alt={selected.name} className="max-h-[70vh] max-w-full object-contain" />
            </div>
            {selected.promptUsed && <p className="border-t border-zinc-200 px-4 py-3 text-xs text-zinc-500 dark:border-zinc-800">Prompt: {selected.promptUsed}</p>}
          </div>
        </div>
      )}
    </main>
  );
}
