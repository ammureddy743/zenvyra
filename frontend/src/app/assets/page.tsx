import type { Metadata } from "next";
import { AssetLibrary } from "@/components/AssetLibrary";

export const metadata: Metadata = {
  title: "Asset Library | Zenvyra",
  description: "Browse and download images saved in your browser's Zenvyra library.",
};

export default function AssetsPage() {
  return <AssetLibrary />;
}
