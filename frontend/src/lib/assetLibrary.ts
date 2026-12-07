export type AssetType = "cutout" | "composite";

export interface AssetRecord {
  id: string;
  name: string;
  savedAt: number;
  type: AssetType;
  mimeType: string;
  size: number;
  promptUsed?: string;
  image: Blob;
  thumbnail: Blob;
}

const DB_NAME = "zenvyra-asset-library";
const DB_VERSION = 1;
const STORE_NAME = "assets";

function openDatabase(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === "undefined") {
      reject(new Error("This browser does not support a local asset library."));
      return;
    }
    const request = indexedDB.open(DB_NAME, DB_VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        db.createObjectStore(STORE_NAME, { keyPath: "id" });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("Could not open the asset library."));
  });
}

export async function listAssets(): Promise<AssetRecord[]> {
  const db = await openDatabase();
  try {
    return await new Promise((resolve, reject) => {
      const request = db.transaction(STORE_NAME, "readonly").objectStore(STORE_NAME).getAll();
      request.onsuccess = () => resolve((request.result as AssetRecord[]).sort((a, b) => b.savedAt - a.savedAt));
      request.onerror = () => reject(request.error ?? new Error("Could not read saved assets."));
    });
  } finally {
    db.close();
  }
}

export async function saveAsset(record: AssetRecord): Promise<void> {
  const db = await openDatabase();
  try {
    await new Promise<void>((resolve, reject) => {
      const transaction = db.transaction(STORE_NAME, "readwrite");
      transaction.objectStore(STORE_NAME).put(record);
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => reject(transaction.error ?? new Error("Could not save this asset."));
      transaction.onabort = () => reject(transaction.error ?? new Error("Saving this asset was cancelled."));
    });
  } finally {
    db.close();
  }
}

export async function deleteAsset(id: string): Promise<void> {
  const db = await openDatabase();
  try {
    await new Promise<void>((resolve, reject) => {
      const transaction = db.transaction(STORE_NAME, "readwrite");
      transaction.objectStore(STORE_NAME).delete(id);
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => reject(transaction.error ?? new Error("Could not delete this asset."));
    });
  } finally {
    db.close();
  }
}

export async function deleteAssets(ids: string[]): Promise<void> {
  if (!ids.length) return;
  const db = await openDatabase();
  try {
    await new Promise<void>((resolve, reject) => {
      const transaction = db.transaction(STORE_NAME, "readwrite");
      const store = transaction.objectStore(STORE_NAME);
      ids.forEach((id) => store.delete(id));
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => reject(transaction.error ?? new Error("Could not delete the selected assets."));
      transaction.onabort = () => reject(transaction.error ?? new Error("Deleting the selected assets was cancelled."));
    });
  } finally {
    db.close();
  }
}

export async function makeAssetThumbnail(image: Blob, maxSide = 360): Promise<Blob> {
  const imageUrl = URL.createObjectURL(image);
  try {
    const decoded = await new Promise<HTMLImageElement>((resolve, reject) => {
      const element = new Image();
      element.onload = () => resolve(element);
      element.onerror = () => reject(new Error("Could not create an asset preview."));
      element.src = imageUrl;
    });
    const scale = Math.min(1, maxSide / Math.max(decoded.naturalWidth, decoded.naturalHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(decoded.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(decoded.naturalHeight * scale));
    const context = canvas.getContext("2d");
    if (!context) throw new Error("Could not create an asset preview.");
    context.drawImage(decoded, 0, 0, canvas.width, canvas.height);
    const thumbnail = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/webp", 0.78));
    if (!thumbnail) throw new Error("Could not encode the asset preview.");
    return thumbnail;
  } finally {
    URL.revokeObjectURL(imageUrl);
  }
}
