import { getSupabaseClient } from "@/lib/supabase";
import { makeAssetThumbnail, saveAsset, type AssetRecord } from "@/lib/assetLibrary";

export interface AssetSyncResult {
  uploaded: number;
  alreadySynced: number;
}

export async function downloadAssetsFromCloud(localAssets: AssetRecord[]): Promise<number> {
  if (typeof navigator !== "undefined" && !navigator.onLine) {
    throw new Error("You are offline. Connect to the internet and retry.");
  }
  const supabase = getSupabaseClient();
  if (!supabase) throw new Error("Cloud sync is not configured for this app.");
  const { data: sessionData, error: sessionError } = await supabase.auth.getSession();
  const user = sessionData.session?.user;
  if (sessionError || !user) throw new Error("Sign in with your Supabase account to download cloud assets.");

  const { data: remoteAssets, error } = await supabase
    .from("assets")
    .select("id, name, type, prompt_used, storage_path, thumbnail_path, created_at")
    .eq("user_id", user.id)
    .order("created_at", { ascending: false });
  if (error) throw new Error(`Could not list cloud assets: ${error.message}`);

  const localIds = new Set(localAssets.map((asset) => asset.id));
  const bucket = supabase.storage.from("zenvyra-user-assets");
  let downloaded = 0;
  for (const remote of remoteAssets ?? []) {
    if (localIds.has(remote.id)) continue;
    const [imageResult, thumbnailResult] = await Promise.all([
      bucket.download(remote.storage_path),
      bucket.download(remote.thumbnail_path),
    ]);
    if (imageResult.error || !imageResult.data) {
      throw new Error(`Could not download ${remote.name}: ${imageResult.error?.message ?? "Image data is missing."}`);
    }
    const thumbnail = thumbnailResult.data ?? await makeAssetThumbnail(imageResult.data);
    await saveAsset({
      id: remote.id,
      name: remote.name,
      savedAt: Date.parse(remote.created_at),
      type: remote.type,
      mimeType: imageResult.data.type || "image/png",
      size: imageResult.data.size,
      promptUsed: remote.prompt_used ?? undefined,
      image: imageResult.data,
      thumbnail,
    });
    localIds.add(remote.id);
    downloaded += 1;
  }
  return downloaded;
}

export async function syncAssetsToCloud(
  assets: AssetRecord[],
  onProgress?: (completed: number, total: number) => void
): Promise<AssetSyncResult> {
  if (typeof navigator !== "undefined" && !navigator.onLine) {
    throw new Error("You are offline. Your assets remain saved on this device.");
  }
  const supabase = getSupabaseClient();
  if (!supabase) throw new Error("Cloud sync is not configured for this app.");

  const { data: sessionData, error: sessionError } = await supabase.auth.getSession();
  const user = sessionData.session?.user;
  if (sessionError || !user) throw new Error("Sign in with your Supabase account to sync assets.");

  const ids = assets.map((asset) => asset.id);
  let existing = new Set<string>();
  if (ids.length) {
    const { data, error } = await supabase
      .from("assets")
      .select("id")
      .eq("user_id", user.id)
      .in("id", ids);
    if (error) throw new Error(`Could not check cloud assets: ${error.message}`);
    existing = new Set((data ?? []).map((row) => row.id as string));
  }

  let uploaded = 0;
  let alreadySynced = 0;
  for (const [index, asset] of assets.entries()) {
    if (existing.has(asset.id)) {
      alreadySynced += 1;
      onProgress?.(index + 1, assets.length);
      continue;
    }

    const root = `${user.id}/${asset.id}`;
    const imagePath = `${root}/image.${extensionFor(asset.mimeType)}`;
    const thumbnailPath = `${root}/thumbnail.webp`;
    const bucket = supabase.storage.from("zenvyra-user-assets");
    const imageUpload = await bucket.upload(imagePath, asset.image, {
      contentType: asset.mimeType,
      upsert: false,
    });
    if (imageUpload.error) throw new Error(`Could not upload ${asset.name}: ${imageUpload.error.message}`);

    const thumbnailUpload = await bucket.upload(thumbnailPath, asset.thumbnail, {
      contentType: "image/webp",
      upsert: false,
    });
    if (thumbnailUpload.error) {
      try { await bucket.remove([imagePath]); } catch { /* keep the original upload error */ }
      throw new Error(`Could not upload the preview for ${asset.name}: ${thumbnailUpload.error.message}`);
    }

    const { error: insertError } = await supabase.from("assets").insert({
      id: asset.id,
      user_id: user.id,
      name: asset.name,
      type: asset.type,
      prompt_used: asset.promptUsed ?? null,
      storage_path: imagePath,
      thumbnail_path: thumbnailPath,
      created_at: new Date(asset.savedAt).toISOString(),
    });
    if (insertError) {
      try { await bucket.remove([imagePath, thumbnailPath]); } catch { /* keep the metadata error */ }
      throw new Error(`Could not save ${asset.name} to your cloud library: ${insertError.message}`);
    }
    uploaded += 1;
    onProgress?.(index + 1, assets.length);
  }

  return { uploaded, alreadySynced };
}

function extensionFor(mimeType: string) {
  if (mimeType === "image/jpeg") return "jpg";
  if (mimeType === "image/webp") return "webp";
  return "png";
}
