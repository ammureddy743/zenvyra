import { Suspense } from "react";
import { UpscalerStudio } from "@/components/UpscalerStudio";

export const metadata = {
  title: "Image Upscaler — Zenvyra",
  description: "Upscale photos 2x or 4x with faithful detail, color, and face restoration.",
};

export default function ImageUpscalerPage() {
  return (
    <Suspense fallback={<div className="p-8 text-sm text-zinc-500">Loading studio...</div>}>
      <UpscalerStudio />
    </Suspense>
  );
}
