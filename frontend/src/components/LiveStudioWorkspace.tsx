"use client";

import Link from "next/link";
import {
  ArrowUpRight,
  Eraser,
  Film,
  ImageIcon,
  Maximize2,
  Scissors,
  Sparkles,
  UserSquare2,
  Wand2,
} from "lucide-react";

type StudioId =
  | "background-remover"
  | "upscaler"
  | "object-remover"
  | "photo-restorer"
  | "passport-maker"
  | "image-generator"
  | "photo-editor"
  | "video-editor";

const STUDIO_TABS: {
  id: StudioId;
  href: string;
  label: string;
  detail: string;
  icon: typeof Scissors;
}[] = [
  {
    id: "background-remover",
    href: "/tools/background-remover",
    label: "Background",
    detail: "Cut out a subject",
    icon: Scissors,
  },
  {
    id: "upscaler",
    href: "/tools/upscaler",
    label: "Upscale",
    detail: "Add image detail",
    icon: Maximize2,
  },
  {
    id: "object-remover",
    href: "/tools/object-remover",
    label: "Object removal",
    detail: "Erase distractions",
    icon: Eraser,
  },
  {
    id: "photo-restorer",
    href: "/tools/photo-restorer",
    label: "Photo restore",
    detail: "Repair old photos",
    icon: Wand2,
  },
  {
    id: "passport-maker",
    href: "/tools/passport-maker",
    label: "ID photos",
    detail: "Crop for print",
    icon: UserSquare2,
  },
  {
    id: "image-generator",
    href: "/tools/image-generator",
    label: "Generate",
    detail: "Create image or video",
    icon: Sparkles,
  },
  {
    id: "photo-editor",
    href: "/tools/photo-editor",
    label: "Photo edit",
    detail: "Crop, color, caption",
    icon: ImageIcon,
  },
  {
    id: "video-editor",
    href: "/tools/video-editor",
    label: "Video edit",
    detail: "Trim, songs & filters",
    icon: Film,
  },
];

export function LiveStudioWorkspace() {
  return (
    <section aria-labelledby="workspace-title" className="space-y-5">
      <div className="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
        <div className="overflow-hidden rounded-[1.75rem] border border-zinc-200 bg-white shadow-xl shadow-zinc-950/[0.04] dark:border-white/10 dark:bg-zinc-900/80 dark:shadow-black/20">
          <div className="flex flex-col gap-5 bg-gradient-to-br from-violet-50 via-white to-cyan-50/70 p-5 dark:from-violet-950/30 dark:via-zinc-900 dark:to-cyan-950/20 sm:p-7">
            <div className="flex flex-wrap items-end justify-between gap-4">
              <div>
                <span className="inline-flex items-center gap-2 text-[11px] font-semibold uppercase tracking-[0.18em] text-violet-700 dark:text-violet-300">
                  <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                  Zenvyra workspace
                </span>
                <h2
                  id="workspace-title"
                  className="mt-2 text-2xl font-semibold tracking-tight text-zinc-950 dark:text-white sm:text-3xl"
                >
                  What would you like to make?
                </h2>
                <p className="mt-1.5 max-w-xl text-sm text-zinc-600 dark:text-zinc-400">
                  Choose a focused studio to open its dedicated workspace.
                </p>
              </div>
              <a
                href="#tools"
                className="inline-flex items-center gap-1.5 text-sm font-semibold text-violet-700 transition hover:text-violet-500 dark:text-violet-300"
              >
                View all tools <ArrowUpRight className="h-4 w-4" />
              </a>
            </div>

            <div
              role="navigation"
              aria-label="Choose a studio"
              className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4"
            >
              {STUDIO_TABS.map((tab) => {
                const Icon = tab.icon;
                return (
                  <Link
                    key={tab.id}
                    href={tab.href}
                    className="group flex min-h-[94px] items-center justify-between gap-3 rounded-2xl border border-zinc-200/80 bg-white/80 p-3.5 sm:p-4 text-left text-zinc-800 transition duration-200 hover:-translate-y-0.5 hover:border-violet-400 hover:bg-white hover:shadow-md dark:border-white/10 dark:bg-zinc-950/50 dark:text-zinc-200 dark:hover:border-violet-500/60 dark:hover:bg-zinc-950"
                  >
                    <span className="flex items-center gap-3 min-w-0">
                      <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-violet-500/10 text-violet-700 dark:text-violet-300 group-hover:bg-violet-600 group-hover:text-white transition-colors">
                        <Icon className="h-5 w-5" />
                      </span>
                      <span className="min-w-0">
                        <span className="block text-sm font-semibold leading-tight">
                          {tab.label}
                        </span>
                        <span className="mt-1 block text-xs leading-snug text-zinc-500 dark:text-zinc-400">
                          {tab.detail}
                        </span>
                      </span>
                    </span>
                    <ArrowUpRight className="h-4 w-4 shrink-0 text-zinc-400 group-hover:text-violet-500 transition-colors" />
                  </Link>
                );
              })}
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
