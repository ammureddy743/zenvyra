"use client";

import React, { createContext, useContext, useEffect, useRef, useState } from "react";

const DAILY_LIMIT = 10;
const DEV_CREDITS = 9999;
const IS_DEV = process.env.NODE_ENV !== "production";
const STORAGE_KEY = "zenvyra-daily-credits";

interface CreditsContextValue {
  credits: number;
  dailyLimit: number;
  isUnlimited: boolean;
  consumeCredit: () => boolean;
}

const CreditsContext = createContext<CreditsContextValue>({
  credits: IS_DEV ? DEV_CREDITS : DAILY_LIMIT,
  dailyLimit: DAILY_LIMIT,
  isUnlimited: IS_DEV,
  consumeCredit: () => true,
});

export function CreditsProvider({ children }: { children: React.ReactNode }) {
  const initialCredits = IS_DEV ? DEV_CREDITS : DAILY_LIMIT;
  const [credits, setCredits] = useState<number>(initialCredits);
  const creditsRef = useRef(initialCredits);

  useEffect(() => {
    if (IS_DEV) return;

    const today = new Date().toISOString().slice(0, 10);
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw) as { date: string; remaining: number };
        if (parsed.date === today && typeof parsed.remaining === "number") {
          const remaining = Math.max(0, Math.min(DAILY_LIMIT, parsed.remaining));
          creditsRef.current = remaining;
          setCredits(remaining);
          return;
        }
      }
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({ date: today, remaining: DAILY_LIMIT })
      );
    } catch {
      // Ignore storage errors in restricted environments
    }
  }, []);

  const consumeCredit = (): boolean => {
    if (IS_DEV) return true;
    if (creditsRef.current <= 0) return false;
    const next = creditsRef.current - 1;
    creditsRef.current = next;
    setCredits(next);
    const today = new Date().toISOString().slice(0, 10);
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({ date: today, remaining: next })
      );
    } catch {
      // Ignore storage errors
    }
    return true;
  };

  return (
    <CreditsContext.Provider
      value={{
        credits,
        dailyLimit: DAILY_LIMIT,
        isUnlimited: IS_DEV,
        consumeCredit,
      }}
    >
      {children}
    </CreditsContext.Provider>
  );
}

export function useCredits() {
  return useContext(CreditsContext);
}
